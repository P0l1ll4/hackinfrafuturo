"""Punto de entrada del Worker ETL automático (Descubrimiento Top 3 -> Apify -> JSON v1.0)."""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

from dotenv import load_dotenv

_MODULE_ROOT = Path(__file__).resolve().parent.parent
if str(_MODULE_ROOT) not in sys.path:
    sys.path.insert(0, str(_MODULE_ROOT))

from worker.apify_client_wrapper import (
    MAX_TOP_COMPETITORS,
    ApifyInstagramScraper,
    DiscoveredAccount,
    ScrapeMode,
)
from worker.file_storage import (
    MODULE_ROOT,
    ensure_data_directories,
    resolve_data_dir,
    to_relative_posix_path,
    update_cache_index_entry,
    write_dataset_atomic,
)
from worker.logger import configure_worker_logging, log_event
from worker.media_downloader import MediaDownloader
from worker.normalizer import (
    build_business_entry,
    build_cache_key,
    build_dataset,
    extract_display_url,
    extract_shortcode,
    merge_normalized_posts,
    normalize_handle,
    normalize_post,
)

logger = logging.getLogger("worker.main")


def _infer_item_handle(
    raw_item: Mapping[str, Any],
    known_handles: Sequence[str],
) -> str | None:
    """Resuelve a qué cuenta del Top 3 pertenece un ítem retornado por Apify."""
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


def run_worker(
    *,
    pyme_type: str,
    city: str,
    mode: ScrapeMode = "both",
    data_dir: str | Path | None = None,
    base_dir: Path = MODULE_ROOT,
    ttl_days: int | None = None,
    max_posts_per_profile: int | None = None,
    top_competitors: int | None = None,
    discovery_search_limit: int | None = None,
    scraper: ApifyInstagramScraper | None = None,
    downloader: MediaDownloader | None = None,
    now: datetime | None = None,
    configure_logging: bool = True,
) -> dict[str, Any]:
    """Ejecuta el pipeline ETL 100% automático: Top 3 por seguidores -> Posts/Reels -> Media -> JSON v1.0."""
    started = time.monotonic()
    resolved_data_dir = resolve_data_dir(data_dir, base_dir=base_dir)
    ensure_data_directories(resolved_data_dir)

    if configure_logging:
        configure_worker_logging(resolved_data_dir)

    effective_ttl = (
        ttl_days if ttl_days is not None else int(os.getenv("CACHE_TTL_DAYS", "30"))
    )
    effective_max_posts = (
        max_posts_per_profile
        if max_posts_per_profile is not None
        else int(os.getenv("MAX_POSTS_PER_PROFILE", "10"))
    )
    effective_top_n = (
        top_competitors
        if top_competitors is not None
        else int(os.getenv("TOP_COMPETITORS", str(MAX_TOP_COMPETITORS)))
    )
    if effective_top_n < 1 or effective_top_n > MAX_TOP_COMPETITORS:
        raise ValueError(
            f"top_competitors debe estar entre 1 y {MAX_TOP_COMPETITORS} (recibido: {effective_top_n})."
        )

    effective_search_limit = (
        discovery_search_limit
        if discovery_search_limit is not None
        else int(os.getenv("DISCOVERY_SEARCH_LIMIT", "15"))
    )

    cache_key = build_cache_key(pyme_type, city)

    log_event(
        logger,
        logging.INFO,
        "worker_started",
        f"Iniciando worker ETL automático para '{cache_key}' (Top {effective_top_n})",
        cache_key=cache_key,
        pyme_type=pyme_type,
        city=city,
        mode=mode,
        top_competitors=effective_top_n,
        max_posts_per_profile=effective_max_posts,
    )

    # Marcar in_progress (idempotente si el orquestador ya lo marcó).
    update_cache_index_entry(
        data_dir=resolved_data_dir,
        cache_key=cache_key,
        pyme_type=pyme_type,
        city=city,
        status="in_progress",
        ttl_days=effective_ttl,
        base_dir=base_dir,
        now=now,
    )

    owns_downloader = downloader is None
    active_downloader = downloader or MediaDownloader(
        data_dir=resolved_data_dir,
        base_dir=base_dir,
    )

    try:
        active_scraper = scraper or ApifyInstagramScraper(
            max_posts_per_profile=effective_max_posts,
            top_competitors=effective_top_n,
            discovery_search_limit=effective_search_limit,
        )

        # Paso 0: Descubrimiento automático del Top 3 local con más seguidores.
        discovered_accounts: list[DiscoveredAccount] = active_scraper.discover_top_competitors(
            pyme_type,
            city,
            top_n=effective_top_n,
            search_limit=effective_search_limit,
        )
        handles = [acc.ig_handle for acc in discovered_accounts]
        account_map: dict[str, DiscoveredAccount] = {
            acc.ig_handle: acc for acc in discovered_accounts
        }
        discovered_names: dict[str, str] = {
            acc.ig_handle: acc.name for acc in discovered_accounts
        }
        posts_by_handle: dict[str, dict[str, dict[str, Any]]] = {h: {} for h in handles}

        # Paso 2: Extracción de Posts y Reels para el Top 3.
        raw_records = active_scraper.fetch_profiles_content(
            handles,
            mode=mode,
            results_limit=effective_max_posts,
        )

        execution_time = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)

        for source_actor, raw_item in raw_records:
            handle = _infer_item_handle(raw_item, handles)
            if handle is None:
                log_event(
                    logger,
                    logging.WARNING,
                    "post_handle_unmatched",
                    "Ítem omitido porque no pertenece a ninguna de las cuentas del Top 3.",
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
                display_url = extract_display_url(raw_item)
                local_media_path = active_downloader.download_image(
                    display_url=display_url,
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

        # Mantener orden del ranking Top 3 (mayor followers_count primero).
        business_entries: list[dict[str, Any]] = []
        for account in discovered_accounts:
            handle = account.ig_handle
            sorted_posts = sorted(
                posts_by_handle.get(handle, {}).values(),
                key=lambda post: post["published_at"],
                reverse=True,
            )[:effective_max_posts]

            business_entries.append(
                build_business_entry(
                    ig_handle=handle,
                    name=discovered_names.get(handle) or account.name,
                    followers_count=account_map[handle].followers_count,
                    is_user_owned=False,
                    posts=sorted_posts,
                )
            )

        completion_time = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        dataset = build_dataset(
            pyme_type=pyme_type,
            city=city,
            businesses=business_entries,
            generated_at=completion_time,
        )

        dataset_path = write_dataset_atomic(resolved_data_dir, cache_key, dataset)
        cache_entry = update_cache_index_entry(
            data_dir=resolved_data_dir,
            cache_key=cache_key,
            pyme_type=pyme_type,
            city=city,
            status="ready",
            ttl_days=effective_ttl,
            base_dir=base_dir,
            now=completion_time,
        )

        duration_ms = round((time.monotonic() - started) * 1000, 2)
        log_event(
            logger,
            logging.INFO,
            "worker_completed",
            f"Worker ETL finalizado con éxito para '{cache_key}'",
            cache_key=cache_key,
            file_path=to_relative_posix_path(dataset_path, base_dir=base_dir),
            total_businesses=dataset["metadata"]["total_businesses"],
            total_posts=dataset["metadata"]["total_posts"],
            top_accounts=[
                {"ig_handle": acc.ig_handle, "followers_count": acc.followers_count}
                for acc in discovered_accounts
            ],
            duration_ms=duration_ms,
        )

        return {
            "status": "ready",
            "cache_key": cache_key,
            "file_path": to_relative_posix_path(dataset_path, base_dir=base_dir),
            "cache_entry": cache_entry,
            "metadata": dataset["metadata"],
        }
    except Exception as exc:
        duration_ms = round((time.monotonic() - started) * 1000, 2)
        log_event(
            logger,
            logging.ERROR,
            "worker_failed",
            f"Error crítico ejecutando worker ETL para '{cache_key}': {exc}",
            exc_info=True,
            cache_key=cache_key,
            pyme_type=pyme_type,
            city=city,
            duration_ms=duration_ms,
        )
        try:
            update_cache_index_entry(
                data_dir=resolved_data_dir,
                cache_key=cache_key,
                pyme_type=pyme_type,
                city=city,
                status="failed",
                ttl_days=effective_ttl,
                base_dir=base_dir,
                now=now,
            )
        except Exception as index_exc:
            log_event(
                logger,
                logging.ERROR,
                "cache_index_mark_failed_error",
                f"No se pudo actualizar cache_index a failed para '{cache_key}': {index_exc}",
                exc_info=True,
                cache_key=cache_key,
            )
        raise
    finally:
        if owns_downloader:
            active_downloader.close()


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Worker ETL automático de scraping de Instagram "
            "(Descubrimiento local Top 3 por seguidores -> JSON v1.0 + Media local)"
        )
    )
    parser.add_argument("--pyme-type", required=True, help="Rubro de la PyME (ej. veterinaria)")
    parser.add_argument("--city", required=True, help="Ciudad objetivo (ej. Santiago)")
    parser.add_argument(
        "--mode",
        choices=("both", "posts", "reels"),
        default="both",
        help="Actores de Apify a ejecutar para contenido (default: both)",
    )
    parser.add_argument("--data-dir", default=None, help="Directorio local de datos (override DATA_DIR)")
    parser.add_argument("--ttl-days", type=int, default=None, help="TTL de caché en días")
    parser.add_argument("--max-posts", type=int, default=None, help="Límite de posts por perfil")
    parser.add_argument(
        "--search-limit",
        type=int,
        default=None,
        help="Máximo de candidatos evaluados antes de elegir el Top 3",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    load_dotenv(MODULE_ROOT / ".env", override=False)

    parser = _build_arg_parser()
    args = parser.parse_args(argv)

    try:
        result = run_worker(
            pyme_type=args.pyme_type,
            city=args.city,
            mode=args.mode,
            data_dir=args.data_dir,
            ttl_days=args.ttl_days,
            max_posts_per_profile=args.max_posts,
            discovery_search_limit=args.search_limit,
        )
    except Exception as exc:
        sys.stderr.write(
            json.dumps({"status": "failed", "error": str(exc)}, ensure_ascii=False) + "\n"
        )
        return 1

    sys.stdout.write(json.dumps(result, ensure_ascii=False) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
