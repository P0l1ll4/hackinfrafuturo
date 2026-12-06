"""Servicio de Google Maps: TTL 7 días por local, cooldown 24 h, deltas y ventana 24 meses."""

from __future__ import annotations

import asyncio
import logging
import time
import zlib
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta

import httpx

from app.core.config import get_settings
from app.core.logging import log_event
from app.modules.gmaps.apify_client import GmapsApifyCollector
from app.modules.gmaps.links import place_id_from_url, place_url, resolve_maps_url
from app.modules.gmaps.matching import (
    ClientNotConfirmedError,
    decide_match,
    location_key,
    rank_candidates,
    resolve_choice,
)
from app.modules.gmaps.normalizer import (
    build_group_summary,
    build_place_benchmark,
    haversine_meters,
    normalize_iso_utc,
    normalize_review,
    normalize_text,
    parse_iso_utc,
)
from app.modules.gmaps.schemas import (
    Client,
    ClientCompetitor,
    ClientMatch,
    GmapsAnalyzeRequest,
    GmapsAnalyzeResponse,
    GmapsCacheStats,
    GmapsClientMatchResult,
    GmapsManualRefreshRequest,
    GmapsManualRefreshResponse,
    MatchCandidate,
    MatchMethod,
    PlaceBenchmark,
    PlaceProfile,
    RefreshJob,
    Review,
)
from app.modules.gmaps.storage import GmapsStorage, get_gmaps_storage

logger = logging.getLogger("app.modules.gmaps.service")

NAME_SEARCH_LIMIT = 5
PENDING_CHOICE_TTL = timedelta(minutes=30)
AMBIGUOUS_MESSAGE = (
    "Encontré más de un negocio parecido a «{name}» en Google Maps. ¿Cuál es el tuyo? "
    "Responde con el número o mándame el link de tu ficha de Maps."
)
NOT_FOUND_MESSAGE = (
    "No encontré «{name}» en Google Maps en {city}. "
    "¿Me mandas el link de tu ficha de Maps o la dirección del local?"
)
BAD_LINK_MESSAGE = (
    "No pude abrir ese link de Google Maps. ¿Me mandas otro link o la dirección del local?"
)


def assign_refresh_weekday(seed: str) -> int:
    """Asigna determinísticamente un día de la semana (0=Lun .. 6=Dom) para repartir tráfico."""
    return zlib.crc32(seed.encode("utf-8")) % 7


class GmapsService:
    """Orquesta descubrimiento, perfiles de Maps, reseñas de 24 meses y políticas de refresco."""

    def __init__(
        self,
        storage: GmapsStorage,
        *,
        place_ttl_days: int | None = None,
        manual_cooldown_hours: int | None = None,
        review_window_months: int | None = None,
        delta_known_streak_cutoff: int | None = None,
        collector_factory: Callable[[], GmapsApifyCollector] | None = None,
        now_provider: Callable[[], datetime] | None = None,
        url_resolver: Callable[[str], str] | None = None,
    ) -> None:
        settings = get_settings()
        self.storage = storage
        self.place_ttl_days = (
            place_ttl_days if place_ttl_days is not None else settings.gmaps_place_ttl_days
        )
        self.manual_cooldown_hours = (
            manual_cooldown_hours
            if manual_cooldown_hours is not None
            else settings.gmaps_manual_refresh_cooldown_hours
        )
        self.review_window_months = (
            review_window_months
            if review_window_months is not None
            else settings.gmaps_review_window_months
        )
        self.delta_known_streak_cutoff = (
            delta_known_streak_cutoff
            if delta_known_streak_cutoff is not None
            else settings.gmaps_delta_known_streak_cutoff
        )
        self.match_high = settings.gmaps_match_high
        self.match_min_margin = settings.gmaps_match_min_margin
        self.match_low = settings.gmaps_match_low
        self._collector_factory = collector_factory
        self._url_resolver = url_resolver or resolve_maps_url
        self._now_provider = now_provider or (lambda: datetime.now(UTC))
        self._sync_lock = asyncio.Lock()

    def _build_collector(self) -> GmapsApifyCollector:
        if self._collector_factory is not None:
            return self._collector_factory()
        return GmapsApifyCollector()

    def _window_cutoff(self, now: datetime) -> datetime:
        return now.astimezone(UTC) - timedelta(days=30 * self.review_window_months)

    def _is_place_fresh(self, place: PlaceProfile, now: datetime) -> bool:
        synced_at = parse_iso_utc(place.last_synced_at)
        if synced_at is None:
            return False
        return (now - synced_at) < timedelta(days=self.place_ttl_days)

    def _is_in_manual_cooldown(self, place: PlaceProfile, now: datetime) -> bool:
        last_touch = parse_iso_utc(place.last_manual_refresh_at) or parse_iso_utc(
            place.last_synced_at
        )
        if last_touch is None:
            return False
        return (now - last_touch) < timedelta(hours=self.manual_cooldown_hours)

    def _not_confirmed(
        self,
        client: Client,
        status: str,
        message: str,
        candidates: Sequence[MatchCandidate],
        now: datetime,
    ) -> ClientNotConfirmedError:
        """Guarda las opciones pendientes (30 min) y arma el error que corta el análisis."""
        self.storage.upsert_client(
            client.model_copy(
                update={
                    "pending_candidates": list(candidates),
                    "pending_expires_at": (
                        normalize_iso_utc(now + PENDING_CHOICE_TTL) if candidates else None
                    ),
                }
            )
        )
        return ClientNotConfirmedError(
            GmapsClientMatchResult(status=status, message=message, candidates=list(candidates))
        )

    def _pending_expired(self, client: Client, now: datetime) -> bool:
        expires_at = parse_iso_utc(client.pending_expires_at)
        return expires_at is None or now >= expires_at

    def _place_by_id(
        self, place_id: str, get_collector: Callable[[], GmapsApifyCollector]
    ) -> PlaceProfile | None:
        return self.storage.get_place(place_id) or get_collector().fetch_place_by_url(
            place_url(place_id)
        )

    def _match_by_name(
        self,
        client: Client,
        request: GmapsAnalyzeRequest,
        *,
        now: datetime,
        get_collector: Callable[[], GmapsApifyCollector],
    ) -> tuple[MatchMethod, MatchCandidate]:
        """Primero los locales ya guardados en la ciudad; si no alcanza, busca el nombre en Maps."""
        name = request.client_name or ""
        location = request.client_location or request.city
        thresholds = {
            "high": self.match_high,
            "min_margin": self.match_min_margin,
            "low": self.match_low,
        }
        city_key = location_key(request.city)
        pool = {
            p.place_id: p
            for p in self.storage.list_places()
            if p.address and city_key in normalize_text(p.address)
        }
        ranked = rank_candidates(
            name, list(pool.values()), pyme_type=request.pyme_type, location=location
        )
        status, picked = decide_match(ranked, **thresholds)
        method: MatchMethod = "cache"

        if status != "ok":
            query = f"{name} {request.client_location or ''}".strip()
            found = get_collector().search_places(
                query=query, city=request.city, limit=NAME_SEARCH_LIMIT
            )
            pool.update({p.place_id: self.storage.upsert_place(p) for p in found})
            ranked = rank_candidates(
                name, list(pool.values()), pyme_type=request.pyme_type, location=location
            )
            status, picked = decide_match(ranked, **thresholds)
            method = "search"

        if status == "ambiguous":
            raise self._not_confirmed(
                client, "ambiguous", AMBIGUOUS_MESSAGE.format(name=name), picked, now
            )
        if status == "not_found":
            raise self._not_confirmed(
                client,
                "not_found",
                NOT_FOUND_MESSAGE.format(name=name, city=request.city),
                [],
                now,
            )
        return method, picked[0]

    def _resolve_client_place(
        self,
        client: Client,
        request: GmapsAnalyzeRequest,
        *,
        now: datetime,
        get_collector: Callable[[], GmapsApifyCollector],
    ) -> tuple[Client, PlaceProfile | None, ClientMatch | None]:
        """Ficha confirmada de la pyme cliente. Sin confirmar, lanza `ClientNotConfirmedError`.

        Orden: link de Maps > place_id > elección entre opciones pendientes > place_id ya
        guardado > búsqueda por nombre. Sin nombre ni ficha, el análisis es solo de mercado.
        """
        score: float | None = None
        method: MatchMethod
        if request.client_maps_url:
            method = "link"
            try:
                url = self._url_resolver(request.client_maps_url)
            except (ValueError, httpx.HTTPError) as exc:
                raise self._not_confirmed(client, "not_found", BAD_LINK_MESSAGE, [], now) from exc
            place_id = place_id_from_url(url)
            place = (self.storage.get_place(place_id) if place_id else None) or (
                get_collector().fetch_place_by_url(url)
            )
        elif request.client_place_id:
            method = "place_id"
            place = self._place_by_id(request.client_place_id, get_collector)
        elif client.pending_candidates and (
            request.client_choice or not self._pending_expired(client, now)
        ):
            method = "choice"
            chosen = (
                resolve_choice(
                    request.client_choice,
                    client.pending_candidates,
                    high=self.match_high,
                    min_margin=self.match_min_margin,
                )
                if request.client_choice and not self._pending_expired(client, now)
                else None
            )
            if chosen is None:
                raise self._not_confirmed(
                    client,
                    "ambiguous",
                    AMBIGUOUS_MESSAGE.format(name=request.client_name or client.name),
                    client.pending_candidates,
                    now,
                )
            score = next(c.score for c in client.pending_candidates if c.place_id == chosen)
            place = self._place_by_id(chosen, get_collector)
        elif client.place_id:
            method = "stored"
            place = self._place_by_id(client.place_id, get_collector)
        elif request.client_name:
            method, candidate = self._match_by_name(
                client, request, now=now, get_collector=get_collector
            )
            score = candidate.score
            place = self.storage.get_place(candidate.place_id)
        else:
            return client, None, None

        if place is None:
            raise self._not_confirmed(
                client,
                "not_found",
                NOT_FOUND_MESSAGE.format(
                    name=request.client_name or client.name, city=request.city
                ),
                [],
                now,
            )
        place = self.storage.upsert_place(place)
        client = self.storage.upsert_client(
            client.model_copy(
                update={
                    "place_id": place.place_id,
                    "pending_candidates": [],
                    "pending_expires_at": None,
                }
            )
        )
        match = ClientMatch(
            place_id=place.place_id,
            name=place.name,
            address=place.address,
            score=score,
            method=method,
        )
        return client, place, match

    def _find_or_create_client_sync(
        self,
        *,
        pyme_type: str,
        city: str,
        client_name: str | None,
        client_place_id: str | None,
        now: datetime,
    ) -> Client:
        norm_name = normalize_text(client_name or f"{pyme_type} {city}")
        norm_rubro = normalize_text(pyme_type)
        norm_city = normalize_text(city)

        for existing in self.storage.list_clients():
            if client_place_id and existing.place_id == client_place_id:
                return existing
            if (
                normalize_text(existing.name) == norm_name
                and normalize_text(existing.pyme_type) == norm_rubro
                and normalize_text(existing.city) == norm_city
            ):
                return existing

        seed = f"{norm_name}|{norm_rubro}|{norm_city}"
        client = Client(
            name=(client_name or f"{pyme_type.title()} ({city})").strip(),
            place_id=client_place_id,
            pyme_type=pyme_type.strip(),
            city=city.strip(),
            refresh_weekday=assign_refresh_weekday(seed),
            created_at=normalize_iso_utc(now),
        )
        return self.storage.upsert_client(client)

    def _sync_reviews_for_places_sync(
        self,
        *,
        places: Sequence[PlaceProfile],
        max_reviews_per_place: int,
        force_refresh: bool,
        now: datetime,
        stats: GmapsCacheStats,
        collector: GmapsApifyCollector | None = None,
    ) -> tuple[list[str], list[str], list[str]]:
        """Aplica TTL 7d, cooldown 24h y optimización delta por `place_id`."""
        to_fetch: list[tuple[PlaceProfile, bool]] = []  # (place, is_delta)
        refreshed_ids: list[str] = []
        cooldown_skipped_ids: list[str] = []
        delta_skipped_ids: list[str] = []

        for place in places:
            stored = self.storage.get_place(place.place_id)
            effective = stored if stored is not None else place

            # Mantener perfil actualizado del descubrimiento preservando metadata de sync.
            if stored is not None:
                merged_place = place.model_copy(
                    update={
                        "last_synced_at": stored.last_synced_at,
                        "last_manual_refresh_at": stored.last_manual_refresh_at,
                        "last_reviews_count_synced": stored.last_reviews_count_synced,
                    }
                )
                effective = self.storage.upsert_place(merged_place)
            else:
                effective = self.storage.upsert_place(place)

            if not force_refresh and self._is_place_fresh(effective, now):
                stats.places_cache_hit += 1
                continue

            if force_refresh and self._is_in_manual_cooldown(effective, now):
                stats.places_cooldown_skipped += 1
                cooldown_skipped_ids.append(effective.place_id)
                log_event(
                    logger,
                    logging.WARNING,
                    "gmaps_manual_cooldown_active",
                    f"Refresco manual omitido para '{effective.name}' ({effective.place_id}): "
                    f"cooldown mínimo de {self.manual_cooldown_hours}h vigente.",
                    place_id=effective.place_id,
                    cooldown_hours=self.manual_cooldown_hours,
                )
                continue

            # Optimización Delta: si el total de reseñas no cambió, saltar local.
            if (
                effective.last_synced_at is not None
                and effective.last_reviews_count_synced is not None
                and effective.reviews_count == effective.last_reviews_count_synced
            ):
                stats.places_delta_skipped += 1
                delta_skipped_ids.append(effective.place_id)
                updated = effective.model_copy(
                    update={
                        "last_synced_at": normalize_iso_utc(now),
                        **(
                            {"last_manual_refresh_at": normalize_iso_utc(now)}
                            if force_refresh
                            else {}
                        ),
                    }
                )
                self.storage.upsert_place(updated)
                log_event(
                    logger,
                    logging.INFO,
                    "gmaps_delta_unchanged_skipped",
                    f"Delta omitido para '{effective.name}': total de reseñas sin cambios "
                    f"({effective.reviews_count}).",
                    place_id=effective.place_id,
                    reviews_count=effective.reviews_count,
                )
                continue

            is_delta = effective.last_synced_at is not None
            to_fetch.append((effective, is_delta))

        if to_fetch:
            active_collector = collector or self._build_collector()
            cutoff_dt = self._window_cutoff(now)
            start_date_str = cutoff_dt.strftime("%Y-%m-%d")

            raw_by_place = active_collector.fetch_reviews_for_places(
                [p for p, _ in to_fetch],
                max_reviews_per_place=max_reviews_per_place,
                reviews_start_date=start_date_str,
            )

            now_iso = normalize_iso_utc(now)
            for place, is_delta in to_fetch:
                raw_items = raw_by_place.get(place.place_id, [])
                normalized_reviews = [
                    normalize_review(item, place_id=place.place_id, seen_at=now)
                    for item in raw_items
                ]
                # Filtrar estrictamente dentro de la ventana de 24 meses.
                in_window = [
                    r
                    for r in normalized_reviews
                    if (parse_iso_utc(r.published_at) or now) >= cutoff_dt
                ]
                streak_cutoff = self.delta_known_streak_cutoff if is_delta else None
                upserted = self.storage.upsert_reviews(
                    in_window,
                    known_streak_cutoff=streak_cutoff,
                )
                stats.reviews_upserted += upserted
                stats.places_synced += 1
                refreshed_ids.append(place.place_id)

                updated_place = place.model_copy(
                    update={
                        "last_synced_at": now_iso,
                        "last_reviews_count_synced": place.reviews_count,
                        **({"last_manual_refresh_at": now_iso} if force_refresh else {}),
                    }
                )
                self.storage.upsert_place(updated_place)

        stats.reviews_pruned_old += self.storage.prune_reviews_before(self._window_cutoff(now))
        return refreshed_ids, cooldown_skipped_ids, delta_skipped_ids

    def _analyze_sync(
        self,
        request: GmapsAnalyzeRequest,
        *,
        now: datetime,
    ) -> GmapsAnalyzeResponse:
        started = time.monotonic()
        stats = GmapsCacheStats()
        client = self._find_or_create_client_sync(
            pyme_type=request.pyme_type,
            city=request.city,
            client_name=request.client_name,
            client_place_id=request.client_place_id,
            now=now,
        )

        job = self.storage.upsert_job(
            RefreshJob(
                job_type="manual_refresh" if request.force_refresh else "discovery",
                payload=request.model_dump(mode="json"),
                priority=1 if request.force_refresh else 5,
                status="running",
                attempts=1,
                created_at=normalize_iso_utc(now),
            )
        )

        collector: GmapsApifyCollector | None = None

        def get_collector() -> GmapsApifyCollector:
            nonlocal collector
            if collector is None:
                collector = self._build_collector()
            return collector

        try:
            client, client_place, match = self._resolve_client_place(
                client, request, now=now, get_collector=get_collector
            )
            own_id = client_place.place_id if client_place else None
            # La pyme cliente pudo quedar guardada como competidor en un análisis anterior.
            cached_places = [
                p
                for link in self.storage.list_client_competitors(client.client_id)
                if link.place_id != own_id and (p := self.storage.get_place(link.place_id))
            ]

            all_cached_fresh = (
                not request.force_refresh
                and len(cached_places) >= request.max_competitors
                and all(
                    self._is_place_fresh(p, now) for p in cached_places[: request.max_competitors]
                )
            )

            if all_cached_fresh:
                selected_places = cached_places[: request.max_competitors]
                stats.places_cache_hit += len(selected_places)
                log_event(
                    logger,
                    logging.INFO,
                    "gmaps_client_cache_hit",
                    f"Cache Hit GMaps ($0 Apify) para '{request.pyme_type}' en '{request.city}'",
                    client_id=client.client_id,
                    places_count=len(selected_places),
                )
                if client_place is not None and not self._is_place_fresh(client_place, now):
                    self._sync_reviews_for_places_sync(
                        places=[client_place],
                        max_reviews_per_place=request.max_reviews_per_place,
                        force_refresh=False,
                        now=now,
                        stats=stats,
                        collector=collector,
                    )
            else:
                discovered_places = get_collector().discover_places(
                    pyme_type=request.pyme_type,
                    city=request.city,
                    max_places=request.max_competitors + (1 if own_id else 0),
                )
                for place in discovered_places:
                    if place.place_id == own_id:
                        # Trae la posición real de la pyme en la búsqueda por rubro.
                        client_place = self.storage.upsert_place(place)
                competitor_places = [p for p in discovered_places if p.place_id != own_id]
                selected_places = competitor_places[: request.max_competitors]
                all_to_sync = ([client_place] if client_place else []) + selected_places

                self._sync_reviews_for_places_sync(
                    places=all_to_sync,
                    max_reviews_per_place=request.max_reviews_per_place,
                    force_refresh=request.force_refresh,
                    now=now,
                    stats=stats,
                    collector=collector,
                )

                links = [
                    ClientCompetitor(
                        client_id=client.client_id,
                        place_id=place.place_id,
                        distance_meters=(
                            haversine_meters(
                                client_place.lat,
                                client_place.lng,
                                place.lat,
                                place.lng,
                            )
                            if client_place
                            else None
                        ),
                        maps_rank_position=place.maps_rank_position,
                        active=True,
                    )
                    for place in selected_places
                ]
                self.storage.upsert_client_competitors(links)

            # Releer perfiles y reseñas frescas de almacenamiento y construir benchmarks.
            distance_by_place = {
                link.place_id: link.distance_meters
                for link in self.storage.list_client_competitors(client.client_id)
            }
            cutoff_dt = self._window_cutoff(now)

            client_benchmark: PlaceBenchmark | None = None
            if client.place_id:
                stored_client_place = self.storage.get_place(client.place_id)
                if stored_client_place is not None:
                    own_reviews = [
                        r
                        for r in self.storage.list_reviews([stored_client_place.place_id])
                        if (parse_iso_utc(r.published_at) or now) >= cutoff_dt
                    ]
                    client_benchmark, _ = build_place_benchmark(
                        stored_client_place,
                        own_reviews,
                        window_months=self.review_window_months,
                        distance_meters=0.0,
                    )

            competitor_benchmarks: list[PlaceBenchmark] = []
            all_flagged_reviews: list[Review] = []
            for place in selected_places:
                stored_place = self.storage.get_place(place.place_id) or place
                place_reviews = [
                    r
                    for r in self.storage.list_reviews([stored_place.place_id])
                    if (parse_iso_utc(r.published_at) or now) >= cutoff_dt
                ]
                benchmark, flagged = build_place_benchmark(
                    stored_place,
                    place_reviews,
                    window_months=self.review_window_months,
                    distance_meters=distance_by_place.get(stored_place.place_id),
                )
                competitor_benchmarks.append(benchmark)
                all_flagged_reviews.extend(flagged)

            all_flagged_reviews.sort(key=lambda r: r.published_at, reverse=True)
            summary = build_group_summary(
                pyme_type=request.pyme_type,
                city=request.city,
                competitors=competitor_benchmarks,
                client_benchmark=client_benchmark,
            )

            self.storage.upsert_job(
                job.model_copy(
                    update={
                        "status": "completed",
                        "finished_at": normalize_iso_utc(self._now_provider()),
                    }
                )
            )

            duration_ms = round((time.monotonic() - started) * 1000, 2)
            log_event(
                logger,
                logging.INFO,
                "gmaps_analyze_completed",
                f"Análisis GMaps completado para '{request.pyme_type}' en '{request.city}'",
                client_id=client.client_id,
                competitors_count=len(competitor_benchmarks),
                reviews_in_window=len(all_flagged_reviews),
                cache_stats=stats.model_dump(mode="json"),
                duration_ms=duration_ms,
            )

            return GmapsAnalyzeResponse(
                match=match,
                client=client,
                client_benchmark=client_benchmark,
                summary=summary,
                competitors=competitor_benchmarks,
                reviews=all_flagged_reviews,
                cache_stats=stats,
            )
        except ClientNotConfirmedError as exc:
            self.storage.upsert_job(
                job.model_copy(
                    update={
                        "status": "skipped",
                        "error": f"{exc.result.status}: {exc.result.message}",
                        "finished_at": normalize_iso_utc(self._now_provider()),
                    }
                )
            )
            log_event(
                logger,
                logging.INFO,
                "gmaps_client_not_confirmed",
                f"Análisis GMaps sin informe: pyme cliente {exc.result.status} "
                f"({len(exc.result.candidates)} candidatos)",
                client_id=client.client_id,
                match_status=exc.result.status,
            )
            raise
        except Exception as exc:
            self.storage.upsert_job(
                job.model_copy(
                    update={
                        "status": "failed",
                        "error": str(exc),
                        "finished_at": normalize_iso_utc(self._now_provider()),
                    }
                )
            )
            log_event(
                logger,
                logging.ERROR,
                "gmaps_analyze_failed",
                f"Fallo en análisis GMaps para '{request.pyme_type}' en '{request.city}': {exc}",
                exc_info=True,
                client_id=client.client_id,
            )
            raise

    async def analyze_competitors(
        self,
        request: GmapsAnalyzeRequest,
        *,
        now: datetime | None = None,
    ) -> GmapsAnalyzeResponse:
        current_time = (now or self._now_provider()).astimezone(UTC)
        async with self._sync_lock:
            return await asyncio.to_thread(self._analyze_sync, request, now=current_time)

    def _manual_refresh_sync(
        self,
        request: GmapsManualRefreshRequest,
        *,
        now: datetime,
    ) -> GmapsManualRefreshResponse:
        target_ids = list(dict.fromkeys(request.place_ids))
        if request.client_id:
            client = self.storage.get_client(request.client_id)
            if client is None:
                raise KeyError(f"Cliente GMaps '{request.client_id}' no encontrado.")
            if client.place_id:
                target_ids.append(client.place_id)
            target_ids.extend(
                link.place_id for link in self.storage.list_client_competitors(client.client_id)
            )
            target_ids = list(dict.fromkeys(target_ids))

        places = [p for pid in target_ids if (p := self.storage.get_place(pid)) is not None]
        if not places:
            raise ValueError("No se encontraron locales registrados para refrescar.")

        job = self.storage.upsert_job(
            RefreshJob(
                job_type="manual_refresh",
                payload=request.model_dump(mode="json"),
                priority=1,
                status="running",
                attempts=1,
                created_at=normalize_iso_utc(now),
            )
        )
        stats = GmapsCacheStats()
        try:
            refreshed_ids, cooldown_ids, delta_ids = self._sync_reviews_for_places_sync(
                places=places,
                max_reviews_per_place=request.max_reviews_per_place,
                force_refresh=True,
                now=now,
                stats=stats,
            )
            self.storage.upsert_job(
                job.model_copy(
                    update={
                        "status": "completed",
                        "finished_at": normalize_iso_utc(self._now_provider()),
                    }
                )
            )
            return GmapsManualRefreshResponse(
                job_id=job.id,
                refreshed_place_ids=refreshed_ids,
                cooldown_skipped_place_ids=cooldown_ids,
                delta_skipped_place_ids=delta_ids,
                reviews_upserted=stats.reviews_upserted,
            )
        except Exception as exc:
            self.storage.upsert_job(
                job.model_copy(
                    update={
                        "status": "failed",
                        "error": str(exc),
                        "finished_at": normalize_iso_utc(self._now_provider()),
                    }
                )
            )
            raise

    async def manual_refresh(
        self,
        request: GmapsManualRefreshRequest,
        *,
        now: datetime | None = None,
    ) -> GmapsManualRefreshResponse:
        current_time = (now or self._now_provider()).astimezone(UTC)
        async with self._sync_lock:
            return await asyncio.to_thread(self._manual_refresh_sync, request, now=current_time)

    async def list_due_places_for_weekday(
        self,
        weekday: int,
        *,
        now: datetime | None = None,
    ) -> list[PlaceProfile]:
        """Planificador semanal: retorna locales con TTL de 7 días vencido para el día asignado."""
        current_time = (now or self._now_provider()).astimezone(UTC)

        def _compute() -> list[PlaceProfile]:
            due: dict[str, PlaceProfile] = {}
            for client in self.storage.list_clients():
                if client.refresh_weekday != weekday:
                    continue
                pids = [
                    link.place_id for link in self.storage.list_client_competitors(client.client_id)
                ]
                if client.place_id:
                    pids.append(client.place_id)
                for pid in pids:
                    place = self.storage.get_place(pid)
                    if place is not None and not self._is_place_fresh(place, current_time):
                        due[pid] = place
            return list(due.values())

        return await asyncio.to_thread(_compute)

    async def list_clients(self) -> list[Client]:
        return await asyncio.to_thread(self.storage.list_clients)

    async def list_places(self) -> list[PlaceProfile]:
        return await asyncio.to_thread(self.storage.list_places)

    async def get_place_reviews(self, place_id: str) -> list[Review] | None:
        place = await asyncio.to_thread(self.storage.get_place, place_id)
        if place is None:
            return None
        return await asyncio.to_thread(self.storage.list_reviews, [place_id])


async def fail_interrupted_gmaps_jobs(storage: GmapsStorage) -> int:
    return await asyncio.to_thread(storage.fail_interrupted_jobs)


def get_gmaps_service() -> GmapsService:
    return GmapsService(get_gmaps_storage())
