"""Wrapper de Apify para descubrimiento automático (Top 3) y extracción de Posts/Reels."""

from __future__ import annotations

import contextlib
import logging
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from apify_client import ApifyClient

from app.core.config import get_settings
from app.core.logging import log_event
from app.modules.instagram.normalizer import (
    POST_ACTOR_ID,
    REEL_ACTOR_ID,
    normalize_handle,
    safe_non_negative_int,
)
from app.modules.instagram.schemas import ScrapeMode

logger = logging.getLogger("app.modules.instagram.apify")

SEARCH_ACTOR_ID = "apify/instagram-search-scraper"
PROFILE_ACTOR_ID = "apify/instagram-profile-scraper"
MAX_TOP_COMPETITORS = 3
DEFAULT_DISCOVERY_POLL_INTERVAL_SECONDS = 2.0
DEFAULT_SEARCH_HARD_TIMEOUT_SECONDS = 120
PLACEHOLDER_TOKENS = frozenset({"", "tu_token_aqui", "your_token_here"})


class ApifyScraperError(RuntimeError):
    """Error crítico durante la ejecución de un actor de Apify."""


class CompetitorDiscoveryError(ApifyScraperError):
    """Error cuando el descubrimiento automático no encuentra cuentas públicas válidas."""


@dataclass(frozen=True)
class DiscoveredAccount:
    """Cuenta competidora descubierta automáticamente y rankeada por seguidores."""

    ig_handle: str
    name: str
    followers_count: int


def _extract_raw_followers(raw_item: Mapping[str, Any]) -> int | None:
    for key in ("followersCount", "followers", "followerCount", "follower_count"):
        if key in raw_item and raw_item[key] is not None:
            return safe_non_negative_int(raw_item[key])
    return None


def _is_private_account(raw_item: Mapping[str, Any]) -> bool:
    for key in ("isPrivate", "private", "is_private"):
        value = raw_item.get(key)
        if isinstance(value, bool):
            return value
    return False


def _extract_account_name(raw_item: Mapping[str, Any], fallback_handle: str) -> str:
    for key in ("fullName", "full_name", "name", "ownerFullName"):
        value = raw_item.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return fallback_handle


class ApifyInstagramScraper:
    """Encapsula llamadas a Apify aplicando descubrimiento Top 3, corte anticipado y ahorro."""

    def __init__(
        self,
        api_token: str | None = None,
        *,
        max_posts_per_profile: int | None = None,
        top_competitors: int | None = None,
        discovery_search_limit: int | None = None,
        discovery_min_profiles: int | None = None,
        discovery_cutoff_seconds: float | None = None,
        discovery_poll_interval_seconds: float = DEFAULT_DISCOVERY_POLL_INTERVAL_SECONDS,
        client: Any | None = None,
    ) -> None:
        settings = get_settings()

        self.max_posts_per_profile = (
            max_posts_per_profile
            if max_posts_per_profile is not None
            else settings.instagram_max_posts_per_profile
        )
        if self.max_posts_per_profile < 1:
            raise ValueError("max_posts_per_profile debe ser mayor o igual a 1.")

        raw_top = (
            top_competitors if top_competitors is not None else settings.instagram_top_competitors
        )
        if raw_top < 1 or raw_top > MAX_TOP_COMPETITORS:
            raise ValueError(
                f"top_competitors debe estar entre 1 y {MAX_TOP_COMPETITORS} "
                f"(recibido: {raw_top})."
            )
        self.top_competitors = raw_top

        self.discovery_search_limit = (
            discovery_search_limit
            if discovery_search_limit is not None
            else settings.instagram_discovery_search_limit
        )
        if self.discovery_search_limit < self.top_competitors:
            raise ValueError("discovery_search_limit debe ser mayor o igual a top_competitors.")

        self.discovery_min_profiles = (
            discovery_min_profiles
            if discovery_min_profiles is not None
            else settings.instagram_discovery_min_profiles
        )
        if self.discovery_min_profiles < 1:
            raise ValueError("discovery_min_profiles debe ser mayor o igual a 1.")

        self.discovery_cutoff_seconds = (
            discovery_cutoff_seconds
            if discovery_cutoff_seconds is not None
            else settings.instagram_discovery_cutoff_seconds
        )
        if self.discovery_cutoff_seconds <= 0:
            raise ValueError("discovery_cutoff_seconds debe ser mayor a 0.")

        self.discovery_poll_interval_seconds = max(0.01, discovery_poll_interval_seconds)

        if client is not None:
            self._client = client
            return

        token = (
            api_token if api_token is not None else (settings.apify_api_token or "")
        ).strip()
        if token in PLACEHOLDER_TOKENS:
            raise ApifyScraperError(
                "APIFY_API_TOKEN no está configurado. Define un token válido en apps/api/.env."
            )
        self._client = ApifyClient(token)

    @staticmethod
    def _extract_run_field(run: Any, snake_name: str, camel_name: str) -> Any:
        if isinstance(run, dict):
            return run.get(camel_name) if camel_name in run else run.get(snake_name)
        val = getattr(run, snake_name, None)
        return val if val is not None else getattr(run, camel_name, None)

    def _run_actor(self, actor_id: str, run_input: dict[str, Any]) -> list[dict[str, Any]]:
        started = time.monotonic()
        log_event(
            logger,
            logging.INFO,
            "apify_actor_started",
            f"Ejecutando actor de Apify {actor_id}",
            actor_id=actor_id,
            run_input_keys=sorted(run_input.keys()),
        )
        try:
            run = self._client.actor(actor_id).call(run_input=run_input)
        except Exception as exc:
            duration_ms = round((time.monotonic() - started) * 1000, 2)
            log_event(
                logger,
                logging.ERROR,
                "apify_actor_failed",
                f"Fallo al invocar el actor {actor_id}: {exc}",
                exc_info=True,
                actor_id=actor_id,
                duration_ms=duration_ms,
            )
            raise ApifyScraperError(f"Fallo al invocar el actor {actor_id}: {exc}") from exc

        if run is None:
            log_event(
                logger,
                logging.ERROR,
                "apify_actor_empty_run",
                f"El actor {actor_id} no retornó información de ejecución.",
                actor_id=actor_id,
            )
            raise ApifyScraperError(f"El actor {actor_id} no retornó información de ejecución.")

        status = self._extract_run_field(run, "status", "status")
        if status is not None and str(status).upper() != "SUCCEEDED":
            status_msg = self._extract_run_field(run, "status_message", "statusMessage")
            log_event(
                logger,
                logging.ERROR,
                "apify_actor_non_succeeded",
                f"El actor {actor_id} terminó con estado {status}",
                actor_id=actor_id,
                actor_status=str(status),
                status_message=status_msg,
            )
            raise ApifyScraperError(
                f"El actor {actor_id} terminó con estado {status}: {status_msg or 'sin detalle'}"
            )

        dataset_id = self._extract_run_field(run, "default_dataset_id", "defaultDatasetId")
        if not dataset_id:
            log_event(
                logger,
                logging.ERROR,
                "apify_actor_missing_dataset",
                f"El actor {actor_id} no devolvió un defaultDatasetId válido.",
                actor_id=actor_id,
            )
            raise ApifyScraperError(
                f"El actor {actor_id} no devolvió un defaultDatasetId válido."
            )

        items = [
            item
            for item in self._client.dataset(str(dataset_id)).iterate_items()
            if isinstance(item, dict)
        ]

        duration_ms = round((time.monotonic() - started) * 1000, 2)
        log_event(
            logger,
            logging.INFO,
            "apify_actor_completed",
            f"Actor {actor_id} retornó {len(items)} ítems",
            actor_id=actor_id,
            items_count=len(items),
            duration_ms=duration_ms,
        )
        return items

    def _dataset_item_count(self, dataset_id: str) -> int:
        dataset_client = self._client.dataset(dataset_id)
        if not hasattr(dataset_client, "get"):
            return 0
        try:
            info = dataset_client.get()
        except Exception:
            return 0
        if info is None:
            return 0
        clean_count = self._extract_run_field(info, "clean_item_count", "cleanItemCount")
        raw_count = self._extract_run_field(info, "item_count", "itemCount")
        return max(safe_non_negative_int(clean_count), safe_non_negative_int(raw_count))

    def _abort_run_gracefully(self, run_id: str) -> None:
        run_client = self._client.run(run_id)
        try:
            run_client.abort(gracefully=True)
        except Exception:
            with contextlib.suppress(Exception):
                run_client.abort()
        if hasattr(run_client, "wait_for_finish"):
            with contextlib.suppress(Exception):
                run_client.wait_for_finish(wait_duration=timedelta(seconds=10))

    def _run_search_actor_with_cutoff(
        self,
        run_input: dict[str, Any],
        *,
        search_limit: int,
    ) -> list[dict[str, Any]]:
        """Ejecuta `apify/instagram-search-scraper` con corte anticipado tras timer de 30s.

        Si el actor ya encontró >= `discovery_min_profiles` perfiles pero aún no alcanza
        `search_limit` (ej. 15), inicia un timer de `discovery_cutoff_seconds` (30s).
        Si al vencer ese timer sigue sin llegar a `search_limit`, aborta el actor de forma
        controlada (`gracefully=True`) y continúa con los perfiles ya recolectados.
        """
        actor_client = self._client.actor(SEARCH_ACTOR_ID)
        if not hasattr(actor_client, "start") or not hasattr(self._client, "run"):
            return self._run_actor(SEARCH_ACTOR_ID, run_input)

        started = time.monotonic()
        log_event(
            logger,
            logging.INFO,
            "apify_actor_started",
            f"Ejecutando actor de Apify {SEARCH_ACTOR_ID} "
            f"(corte anticipado {self.discovery_cutoff_seconds:.0f}s desde "
            f"{self.discovery_min_profiles} perfiles)",
            actor_id=SEARCH_ACTOR_ID,
            run_input_keys=sorted(run_input.keys()),
            search_limit=search_limit,
            discovery_min_profiles=self.discovery_min_profiles,
            discovery_cutoff_seconds=self.discovery_cutoff_seconds,
        )

        try:
            run = actor_client.start(
                run_input=run_input,
                run_timeout=timedelta(seconds=DEFAULT_SEARCH_HARD_TIMEOUT_SECONDS),
            )
        except Exception as exc:
            duration_ms = round((time.monotonic() - started) * 1000, 2)
            log_event(
                logger,
                logging.ERROR,
                "apify_actor_failed",
                f"Fallo al iniciar el actor {SEARCH_ACTOR_ID}: {exc}",
                exc_info=True,
                actor_id=SEARCH_ACTOR_ID,
                duration_ms=duration_ms,
            )
            raise ApifyScraperError(f"Fallo al iniciar el actor {SEARCH_ACTOR_ID}: {exc}") from exc

        run_id = self._extract_run_field(run, "id", "id")
        dataset_id = self._extract_run_field(run, "default_dataset_id", "defaultDatasetId")
        if not run_id or not dataset_id:
            raise ApifyScraperError(
                f"El actor {SEARCH_ACTOR_ID} no devolvió id/defaultDatasetId válidos."
            )

        cutoff_timer_started_at: float | None = None
        last_seen_count = 0
        aborted_early = False

        while True:
            current_run = self._client.run(str(run_id)).get()
            status = str(self._extract_run_field(current_run, "status", "status") or "").upper()
            item_count = self._dataset_item_count(str(dataset_id))

            if item_count > last_seen_count:
                log_event(
                    logger,
                    logging.INFO,
                    "discovery_progress",
                    f"Descubrimiento en progreso: {item_count}/{search_limit} perfiles encontrados",
                    actor_id=SEARCH_ACTOR_ID,
                    run_id=str(run_id),
                    found_profiles=item_count,
                    search_limit=search_limit,
                )
                last_seen_count = item_count

            if status == "SUCCEEDED":
                break

            if status in {"FAILED", "TIMED-OUT", "ABORTED"}:
                if item_count > 0 and status in {"TIMED-OUT", "ABORTED"}:
                    log_event(
                        logger,
                        logging.WARNING,
                        "discovery_partial_after_status",
                        f"Actor {SEARCH_ACTOR_ID} terminó con estado {status} "
                        f"con {item_count} perfiles parciales; se continúa con esos resultados.",
                        actor_id=SEARCH_ACTOR_ID,
                        run_id=str(run_id),
                        actor_status=status,
                        found_profiles=item_count,
                    )
                    break

                status_msg = self._extract_run_field(current_run, "status_message", "statusMessage")
                log_event(
                    logger,
                    logging.ERROR,
                    "apify_actor_non_succeeded",
                    f"El actor {SEARCH_ACTOR_ID} terminó con estado {status}",
                    actor_id=SEARCH_ACTOR_ID,
                    actor_status=status,
                    status_message=status_msg,
                )
                raise ApifyScraperError(
                    f"El actor {SEARCH_ACTOR_ID} terminó con estado {status}: "
                    f"{status_msg or 'sin detalle'}"
                )

            if self.discovery_min_profiles <= item_count < search_limit:
                if cutoff_timer_started_at is None:
                    cutoff_timer_started_at = time.monotonic()
                    log_event(
                        logger,
                        logging.INFO,
                        "discovery_cutoff_timer_started",
                        f"Se encontraron {item_count}/{search_limit} perfiles; "
                        f"iniciando timer de corte de {self.discovery_cutoff_seconds:.0f}s.",
                        actor_id=SEARCH_ACTOR_ID,
                        run_id=str(run_id),
                        found_profiles=item_count,
                        search_limit=search_limit,
                        cutoff_seconds=self.discovery_cutoff_seconds,
                    )
                else:
                    elapsed_cutoff = time.monotonic() - cutoff_timer_started_at
                    if elapsed_cutoff >= self.discovery_cutoff_seconds:
                        log_event(
                            logger,
                            logging.WARNING,
                            "discovery_early_cutoff_triggered",
                            f"Corte anticipado tras {elapsed_cutoff:.1f}s con "
                            f"{item_count}/{search_limit} perfiles encontrados. "
                            "Deteniendo búsqueda para continuar con el ranking Top 3.",
                            actor_id=SEARCH_ACTOR_ID,
                            run_id=str(run_id),
                            found_profiles=item_count,
                            search_limit=search_limit,
                            elapsed_cutoff_seconds=round(elapsed_cutoff, 2),
                        )
                        self._abort_run_gracefully(str(run_id))
                        aborted_early = True
                        break

            time.sleep(self.discovery_poll_interval_seconds)

        items = [
            item
            for item in self._client.dataset(str(dataset_id)).iterate_items()
            if isinstance(item, dict)
        ]

        duration_ms = round((time.monotonic() - started) * 1000, 2)
        log_event(
            logger,
            logging.INFO,
            "apify_actor_completed",
            f"Actor {SEARCH_ACTOR_ID} retornó {len(items)} ítems"
            + (" (corte anticipado)" if aborted_early else ""),
            actor_id=SEARCH_ACTOR_ID,
            items_count=len(items),
            aborted_early=aborted_early,
            duration_ms=duration_ms,
        )
        return items

    def discover_top_competitors(
        self,
        pyme_type: str,
        city: str,
        *,
        top_n: int | None = None,
        search_limit: int | None = None,
    ) -> list[DiscoveredAccount]:
        """Busca cuentas locales por `(pyme_type, city)` y retorna estrictamente el Top 3."""
        effective_top_n = top_n if top_n is not None else self.top_competitors
        if effective_top_n < 1 or effective_top_n > MAX_TOP_COMPETITORS:
            raise ValueError(
                f"top_n debe estar entre 1 y {MAX_TOP_COMPETITORS} (recibido: {effective_top_n})."
            )

        effective_search_limit = search_limit or self.discovery_search_limit
        query = f"{pyme_type.strip()} {city.strip()}".strip()

        log_event(
            logger,
            logging.INFO,
            "discovery_started",
            f"Iniciando descubrimiento automático Top {effective_top_n} para '{query}'",
            query=query,
            top_n=effective_top_n,
            search_limit=effective_search_limit,
            discovery_min_profiles=self.discovery_min_profiles,
            discovery_cutoff_seconds=self.discovery_cutoff_seconds,
        )

        raw_candidates = self._run_search_actor_with_cutoff(
            {
                "search": query,
                "searchType": "user",
                "searchLimit": effective_search_limit,
            },
            search_limit=effective_search_limit,
        )

        candidates: dict[str, dict[str, Any]] = {}
        filtered_private = 0
        invalid_entries = 0

        for item in raw_candidates:
            raw_username = (
                item.get("username")
                or item.get("handle")
                or item.get("ig_handle")
                or item.get("url")
            )
            if not isinstance(raw_username, str) or not raw_username.strip():
                invalid_entries += 1
                continue
            try:
                handle = normalize_handle(raw_username)
            except ValueError:
                invalid_entries += 1
                continue

            if _is_private_account(item):
                filtered_private += 1
                continue

            followers = _extract_raw_followers(item)
            name = _extract_account_name(item, handle)

            existing = candidates.get(handle)
            if existing is None:
                candidates[handle] = {
                    "ig_handle": handle,
                    "name": name,
                    "followers_count": followers,
                }
            else:
                if existing["followers_count"] is None and followers is not None:
                    existing["followers_count"] = followers
                if existing["name"] == handle and name != handle:
                    existing["name"] = name

        missing_handles = [
            handle for handle, data in candidates.items() if data["followers_count"] is None
        ]
        if missing_handles:
            log_event(
                logger,
                logging.INFO,
                "discovery_profile_enrichment_started",
                f"Consultando seguidores de {len(missing_handles)} perfiles candidatos",
                missing_count=len(missing_handles),
                handles=missing_handles,
            )
            profile_items = self._run_actor(
                PROFILE_ACTOR_ID,
                {"usernames": missing_handles, "includeContacts": False},
            )
            for profile in profile_items:
                raw_username = profile.get("username") or profile.get("inputUrl")
                if not isinstance(raw_username, str) or not raw_username.strip():
                    continue
                try:
                    handle = normalize_handle(raw_username)
                except ValueError:
                    continue
                if handle not in candidates:
                    continue
                if _is_private_account(profile):
                    filtered_private += 1
                    candidates.pop(handle, None)
                    continue
                followers = _extract_raw_followers(profile)
                if followers is not None:
                    candidates[handle]["followers_count"] = followers
                candidates[handle]["name"] = _extract_account_name(
                    profile,
                    candidates[handle]["name"],
                )

        ranked = sorted(
            (
                DiscoveredAccount(
                    ig_handle=entry["ig_handle"],
                    name=entry["name"],
                    followers_count=safe_non_negative_int(entry["followers_count"]),
                )
                for entry in candidates.values()
            ),
            key=lambda acc: (-acc.followers_count, acc.ig_handle),
        )

        top_accounts = ranked[:effective_top_n]
        if not top_accounts:
            log_event(
                logger,
                logging.ERROR,
                "discovery_no_candidates",
                f"No se encontraron cuentas públicas de Instagram para '{query}'.",
                query=query,
                raw_candidates=len(raw_candidates),
                filtered_private=filtered_private,
                invalid_entries=invalid_entries,
            )
            raise CompetitorDiscoveryError(
                f"No se encontraron cuentas públicas de Instagram para '{query}'."
            )

        if len(top_accounts) < effective_top_n:
            log_event(
                logger,
                logging.WARNING,
                "discovery_fewer_than_top_n",
                f"Solo se encontraron {len(top_accounts)} cuentas públicas "
                f"(objetivo Top {effective_top_n}) para '{query}'.",
                query=query,
                found=len(top_accounts),
                target_top_n=effective_top_n,
            )

        log_event(
            logger,
            logging.INFO,
            "discovery_completed",
            f"Top {len(top_accounts)} seleccionado para '{query}'",
            query=query,
            raw_candidates=len(raw_candidates),
            filtered_private=filtered_private,
            invalid_entries=invalid_entries,
            selected=[
                {"ig_handle": acc.ig_handle, "followers_count": acc.followers_count}
                for acc in top_accounts
            ],
        )
        return top_accounts

    def fetch_posts(
        self,
        handles: Sequence[str],
        *,
        results_limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """Ejecuta `apify/instagram-scraper` solo para posts (sin comentarios)."""
        clean_handles = [normalize_handle(handle) for handle in handles]
        if not clean_handles:
            return []

        limit = results_limit or self.max_posts_per_profile
        run_input = {
            "directUrls": [f"https://www.instagram.com/{h}/" for h in clean_handles],
            "resultsType": "posts",
            "resultsLimit": limit,
            "addParentData": False,
        }
        return self._run_actor(POST_ACTOR_ID, run_input)

    def fetch_reels(
        self,
        handles: Sequence[str],
        *,
        results_limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """Ejecuta `apify/instagram-reel-scraper` para obtener sharesCount y viewsCount."""
        clean_handles = [normalize_handle(handle) for handle in handles]
        if not clean_handles:
            return []

        limit = results_limit or self.max_posts_per_profile
        run_input = {
            "username": clean_handles,
            "resultsLimit": limit,
            "includeSharesCount": True,
        }
        return self._run_actor(REEL_ACTOR_ID, run_input)

    def fetch_profiles_content(
        self,
        handles: Sequence[str],
        *,
        mode: ScrapeMode = "both",
        results_limit: int | None = None,
    ) -> list[tuple[str, dict[str, Any]]]:
        """Ejecuta los actores configurados y etiqueta cada ítem con su `source_actor`."""
        if mode not in ("both", "posts", "reels"):
            raise ValueError(f"Modo de scraping inválido: {mode!r}")

        results: list[tuple[str, dict[str, Any]]] = []
        if mode in ("both", "posts"):
            results.extend(
                (POST_ACTOR_ID, item)
                for item in self.fetch_posts(handles, results_limit=results_limit)
            )
        if mode in ("both", "reels"):
            results.extend(
                (REEL_ACTOR_ID, item)
                for item in self.fetch_reels(handles, results_limit=results_limit)
            )
        return results
