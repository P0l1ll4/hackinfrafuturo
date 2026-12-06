"""Servicio Cache-Aside (TTL 30 días) y pipeline ETL automático Top 3 para Instagram."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from app.core.config import get_settings
from app.core.logging import log_event
from app.modules.instagram.apify_client import (
    MAX_TOP_COMPETITORS,
    ApifyInstagramScraper,
    DiscoveredAccount,
)
from app.modules.instagram.media_downloader import MediaDownloader
from app.modules.instagram.normalizer import (
    build_business_entry,
    build_cache_key,
    build_dataset,
    extract_display_url,
    extract_shortcode,
    merge_normalized_posts,
    normalize_handle,
    normalize_post,
    slugify,
)
from app.modules.instagram.schemas import (
    CacheIndexEntry,
    NormalizedDatasetV1,
    ScrapeMode,
    ScrapeRequest,
    ScrapeResponse,
)
from app.modules.instagram.storage import (
    InstagramStorage,
    atomic_write_json,
    get_instagram_storage,
    to_relative_posix_path,
)

logger = logging.getLogger("app.modules.instagram.service")


def _infer_item_handle(raw_item: Mapping[str, Any], known_handles: Sequence[str]) -> str | None:
    for key in ("ownerUsername", "username", "owner_username", "inputUrl", "url"):
        candidate = raw_item.get(key)
        if not isinstance(candidate, str) or not candidate.strip():
            continue
        if key == "url" and any(seg in candidate for seg in ("/p/", "/reel/", "/reels/", "/tv/")):
            continue
        try:
            normalized = normalize_handle(candidate)
            if normalized in known_handles:
                return normalized
        except ValueError:
            continue

    if len(known_handles) == 1:
        return known_handles[0]
    return None


def _extract_owner_name(raw_item: Mapping[str, Any]) -> str | None:
    for key in ("ownerFullName", "fullName", "owner_full_name", "name"):
        value = raw_item.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _parse_iso_utc(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        iso_candidate = value[:-1] + "+00:00" if value.endswith("Z") else value
        dt = datetime.fromisoformat(iso_candidate)
        return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
    except ValueError:
        return None


class InstagramService:
    """Orquestador Cache-Aside 30 días + ETL automático Top 3 sin dependencias de BD."""

    def __init__(
        self,
        storage: InstagramStorage,
        *,
        ttl_days: int | None = None,
        top_competitors: int | None = None,
        discovery_search_limit: int | None = None,
        discovery_min_profiles: int | None = None,
        discovery_cutoff_seconds: float | None = None,
        max_posts_per_profile: int | None = None,
        scraper_factory: Callable[[], ApifyInstagramScraper] | None = None,
        downloader_factory: Callable[[], MediaDownloader] | None = None,
        now_provider: Callable[[], datetime] | None = None,
    ) -> None:
        settings = get_settings()
        self.storage = storage
        self.ttl_days = ttl_days if ttl_days is not None else settings.instagram_cache_ttl_days
        self.top_competitors = (
            top_competitors
            if top_competitors is not None
            else settings.instagram_top_competitors
        )
        if self.top_competitors < 1 or self.top_competitors > MAX_TOP_COMPETITORS:
            raise ValueError(
                f"top_competitors debe estar entre 1 y {MAX_TOP_COMPETITORS} "
                f"(recibido: {self.top_competitors})."
            )
        self.discovery_search_limit = (
            discovery_search_limit
            if discovery_search_limit is not None
            else settings.instagram_discovery_search_limit
        )
        self.discovery_min_profiles = (
            discovery_min_profiles
            if discovery_min_profiles is not None
            else settings.instagram_discovery_min_profiles
        )
        self.discovery_cutoff_seconds = (
            discovery_cutoff_seconds
            if discovery_cutoff_seconds is not None
            else settings.instagram_discovery_cutoff_seconds
        )
        self.max_posts_per_profile = (
            max_posts_per_profile
            if max_posts_per_profile is not None
            else settings.instagram_max_posts_per_profile
        )
        self._scraper_factory = scraper_factory
        self._downloader_factory = downloader_factory
        self._now_provider = now_provider or (lambda: datetime.now(UTC))
        self._decision_lock = asyncio.Lock()

    def _build_scraper(self) -> ApifyInstagramScraper:
        if self._scraper_factory is not None:
            return self._scraper_factory()
        return ApifyInstagramScraper(
            max_posts_per_profile=self.max_posts_per_profile,
            top_competitors=self.top_competitors,
            discovery_search_limit=self.discovery_search_limit,
            discovery_min_profiles=self.discovery_min_profiles,
            discovery_cutoff_seconds=self.discovery_cutoff_seconds,
        )

    def _build_downloader(self) -> MediaDownloader:
        if self._downloader_factory is not None:
            return self._downloader_factory()
        return MediaDownloader(data_dir=self.storage.data_dir, base_dir=self.storage.base_dir)

    def _decide_cache_state_sync(
        self,
        *,
        pyme_type: str,
        city: str,
        now: datetime,
    ) -> tuple[str, CacheIndexEntry]:
        """Evalúa Cache Hit / In Progress / Cache Miss atómicamente bajo lock de archivo."""
        cache_key = build_cache_key(pyme_type, city)
        with self.storage.cache_index_lock():
            index = self.storage.read_cache_index_unlocked(initialize_if_missing=True)
            existing_raw = index.get(cache_key)
            existing = (
                CacheIndexEntry.model_validate(existing_raw)
                if isinstance(existing_raw, dict)
                else None
            )

            # Caso A — Cache Hit: status == "ready", TTL vigente y archivo en disco.
            if existing is not None and existing.status == "ready":
                expires_at = _parse_iso_utc(existing.expires_at)
                dataset_path = self.storage.resolve_dataset_path(existing.file_path)
                if expires_at is not None and expires_at > now and dataset_path.exists():
                    return ("hit", existing)

            # Caso B — En progreso: bloquear scraping duplicado.
            if existing is not None and existing.status == "in_progress":
                return ("in_progress", existing)

            # Caso C — Cache Miss: marcar in_progress antes de soltar el lock.
            rel_path = to_relative_posix_path(
                self.storage.dataset_path(cache_key),
                base_dir=self.storage.base_dir,
            )
            in_progress_entry = CacheIndexEntry(
                pyme_type=slugify(pyme_type),
                city=slugify(city),
                status="in_progress",
                file_path=rel_path,
                last_scraped_at=existing.last_scraped_at if existing else None,
                expires_at=existing.expires_at if existing else None,
            )
            index[cache_key] = in_progress_entry.model_dump(mode="json")
            atomic_write_json(self.storage.cache_index_path, index)
            return ("miss", in_progress_entry)

    def _run_etl_sync(
        self,
        *,
        pyme_type: str,
        city: str,
        mode: ScrapeMode,
        now: datetime | None = None,
    ) -> tuple[NormalizedDatasetV1, CacheIndexEntry]:
        started = time.monotonic()
        cache_key = build_cache_key(pyme_type, city)
        self.storage.ensure_directories()

        log_event(
            logger,
            logging.INFO,
            "instagram_etl_started",
            f"Iniciando ETL automático Top {self.top_competitors} para '{cache_key}'",
            cache_key=cache_key,
            pyme_type=pyme_type,
            city=city,
            mode=mode,
            top_competitors=self.top_competitors,
            max_posts_per_profile=self.max_posts_per_profile,
        )

        downloader = self._build_downloader()
        try:
            scraper = self._build_scraper()

            # Paso 0: Descubrimiento automático Top 3 por seguidores.
            discovered: list[DiscoveredAccount] = scraper.discover_top_competitors(
                pyme_type,
                city,
                top_n=self.top_competitors,
                search_limit=self.discovery_search_limit,
            )
            handles = [acc.ig_handle for acc in discovered]
            discovered_names = {acc.ig_handle: acc.name for acc in discovered}
            posts_by_handle: dict[str, dict[str, dict[str, Any]]] = {h: {} for h in handles}

            # Paso 2: Extracción de Posts/Reels de Apify para el Top 3.
            raw_records = scraper.fetch_profiles_content(
                handles,
                mode=mode,
                results_limit=self.max_posts_per_profile,
            )
            execution_time = (now or self._now_provider()).astimezone(UTC)

            for source_actor, raw_item in raw_records:
                handle = _infer_item_handle(raw_item, handles)
                if handle is None:
                    log_event(
                        logger,
                        logging.WARNING,
                        "post_handle_unmatched",
                        "Ítem omitido por no pertenecer al Top 3 seleccionado.",
                        cache_key=cache_key,
                        source_actor=source_actor,
                    )
                    continue

                owner_name = _extract_owner_name(raw_item)
                if owner_name and discovered_names.get(handle) == handle:
                    discovered_names[handle] = owner_name

                try:
                    shortcode = extract_shortcode(raw_item)
                except ValueError as exc:
                    log_event(
                        logger,
                        logging.WARNING,
                        "post_invalid_shortcode",
                        f"Ítem omitido por shortcode inválido ({handle}): {exc}",
                        cache_key=cache_key,
                        ig_handle=handle,
                        source_actor=source_actor,
                    )
                    continue

                existing_post = posts_by_handle[handle].get(shortcode)
                local_media_path = existing_post["local_media_path"] if existing_post else ""
                if not local_media_path:
                    local_media_path = downloader.download_image(
                        display_url=extract_display_url(raw_item),
                        cache_key=cache_key,
                        ig_handle=handle,
                        shortcode=shortcode,
                        overwrite=False,
                    )

                normalized_post = normalize_post(
                    raw_item,
                    source_actor=source_actor,
                    local_media_path=local_media_path,
                    fallback_timestamp=execution_time,
                )

                if existing_post is not None:
                    posts_by_handle[handle][shortcode] = merge_normalized_posts(
                        existing_post,
                        normalized_post,
                    )
                else:
                    posts_by_handle[handle][shortcode] = normalized_post

            business_entries: list[dict[str, Any]] = []
            for account in discovered:
                sorted_posts = sorted(
                    posts_by_handle.get(account.ig_handle, {}).values(),
                    key=lambda post: post["published_at"],
                    reverse=True,
                )[: self.max_posts_per_profile]
                business_entries.append(
                    build_business_entry(
                        ig_handle=account.ig_handle,
                        name=discovered_names.get(account.ig_handle) or account.name,
                        followers_count=account.followers_count,
                        is_user_owned=False,
                        posts=sorted_posts,
                    )
                )

            completion_time = (now or self._now_provider()).astimezone(UTC)
            dataset_dict = build_dataset(
                pyme_type=pyme_type,
                city=city,
                businesses=business_entries,
                generated_at=completion_time,
            )
            self.storage.write_dataset_atomic(cache_key, dataset_dict)
            cache_entry = self.storage.update_cache_entry(
                cache_key=cache_key,
                pyme_type=pyme_type,
                city=city,
                status="ready",
                ttl_days=self.ttl_days,
                now=completion_time,
            )

            dataset_model = NormalizedDatasetV1.model_validate(dataset_dict)
            duration_ms = round((time.monotonic() - started) * 1000, 2)
            log_event(
                logger,
                logging.INFO,
                "instagram_etl_completed",
                f"ETL automático Top 3 completado para '{cache_key}'",
                cache_key=cache_key,
                file_path=cache_entry.file_path,
                total_businesses=dataset_model.metadata.total_businesses,
                total_posts=dataset_model.metadata.total_posts,
                top_accounts=[
                    {"ig_handle": acc.ig_handle, "followers_count": acc.followers_count}
                    for acc in discovered
                ],
                duration_ms=duration_ms,
            )
            return dataset_model, cache_entry
        except Exception as exc:
            duration_ms = round((time.monotonic() - started) * 1000, 2)
            log_event(
                logger,
                logging.ERROR,
                "instagram_etl_failed",
                f"Error crítico en ETL de Instagram para '{cache_key}': {exc}",
                exc_info=True,
                cache_key=cache_key,
                pyme_type=pyme_type,
                city=city,
                duration_ms=duration_ms,
            )
            try:
                self.storage.update_cache_entry(
                    cache_key=cache_key,
                    pyme_type=pyme_type,
                    city=city,
                    status="failed",
                    ttl_days=self.ttl_days,
                    now=now,
                )
            except Exception as index_exc:
                log_event(
                    logger,
                    logging.ERROR,
                    "cache_index_mark_failed_error",
                    f"No se pudo marcar failed en cache_index para '{cache_key}': {index_exc}",
                    exc_info=True,
                    cache_key=cache_key,
                )
            raise
        finally:
            downloader.close()

    async def run_background_etl(
        self,
        *,
        pyme_type: str,
        city: str,
        mode: ScrapeMode = "both",
    ) -> None:
        """Ejecuta el ETL en segundo plano capturando errores en logs y `cache_index.json`."""
        try:
            await asyncio.to_thread(
                self._run_etl_sync,
                pyme_type=pyme_type,
                city=city,
                mode=mode,
            )
        except Exception:
            # El error ya quedó registrado en `errors.log` y marcado como `failed`.
            return

    async def get_or_scrape_dataset(
        self,
        request: ScrapeRequest,
        *,
        now: datetime | None = None,
    ) -> ScrapeResponse:
        """Flujo Cache-Aside completo: Hit ($0) | In Progress (lock) | Miss (ETL Top 3)."""
        started = time.monotonic()
        cache_key = build_cache_key(request.pyme_type, request.city)
        current_time = (now or self._now_provider()).astimezone(UTC)

        async with self._decision_lock:
            decision, entry = await asyncio.to_thread(
                self._decide_cache_state_sync,
                pyme_type=request.pyme_type,
                city=request.city,
                now=current_time,
            )

        if decision == "hit":
            dataset = await asyncio.to_thread(
                self.storage.read_dataset,
                cache_key,
                file_path=entry.file_path,
            )
            log_event(
                logger,
                logging.INFO,
                "cache_hit",
                f"Cache Hit para '{cache_key}' ($0 Apify)",
                cache_key=cache_key,
                file_path=entry.file_path,
                expires_at=entry.expires_at,
                duration_ms=round((time.monotonic() - started) * 1000, 2),
            )
            return ScrapeResponse(
                status="ready",
                cache_hit=True,
                cache_key=cache_key,
                file_path=entry.file_path,
                cache_entry=entry,
                data=dataset,
            )

        if decision == "in_progress":
            log_event(
                logger,
                logging.WARNING,
                "cache_in_progress_blocked",
                f"Consulta bloqueada porque '{cache_key}' ya se encuentra en progreso.",
                cache_key=cache_key,
                file_path=entry.file_path,
            )
            return ScrapeResponse(
                status="in_progress",
                cache_hit=False,
                cache_key=cache_key,
                file_path=entry.file_path,
                cache_entry=entry,
                message=(
                    f"Scraping ya en progreso para '{cache_key}'. "
                    "Espera a que finalice para evitar duplicar créditos de Apify."
                ),
            )

        log_event(
            logger,
            logging.INFO,
            "cache_miss_triggered",
            f"Cache Miss para '{cache_key}'. Iniciando scraping automático Top 3.",
            cache_key=cache_key,
            mode=request.mode,
            wait_for_completion=request.wait_for_completion,
        )

        if not request.wait_for_completion:
            return ScrapeResponse(
                status="in_progress",
                cache_hit=False,
                cache_key=cache_key,
                file_path=entry.file_path,
                cache_entry=entry,
                message=f"Scraping automático Top 3 encolado para '{cache_key}'.",
            )

        dataset, updated_entry = await asyncio.to_thread(
            self._run_etl_sync,
            pyme_type=request.pyme_type,
            city=request.city,
            mode=request.mode,
            now=now,
        )
        return ScrapeResponse(
            status="ready",
            cache_hit=False,
            cache_key=cache_key,
            file_path=updated_entry.file_path,
            cache_entry=updated_entry,
            data=dataset,
        )

    async def list_cache_index(self) -> dict[str, CacheIndexEntry]:
        return await asyncio.to_thread(self.storage.read_cache_index)

    async def get_cached_dataset(self, cache_key: str) -> NormalizedDatasetV1 | None:
        index = await self.list_cache_index()
        entry = index.get(cache_key)
        if entry is None or entry.status != "ready":
            return None
        path = self.storage.resolve_dataset_path(entry.file_path)
        if not path.exists():
            return None
        return await asyncio.to_thread(
            self.storage.read_dataset,
            cache_key,
            file_path=entry.file_path,
        )


async def fail_interrupted_scrapes(storage: InstagramStorage) -> int:
    return await asyncio.to_thread(storage.fail_interrupted_scrapes)


def get_instagram_service() -> InstagramService:
    return InstagramService(get_instagram_storage())
