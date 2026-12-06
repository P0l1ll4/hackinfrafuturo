"""Interfaz CLI del módulo de Instagram (modo automático Top 3 + Cache-Aside 30 días)."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Sequence
from pathlib import Path

from app.core.config import get_settings
from app.core.logging import configure_logging
from app.modules.instagram.schemas import ScrapeRequest
from app.modules.instagram.service import InstagramService
from app.modules.instagram.storage import InstagramStorage


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "CLI de scraping automático de Instagram "
            "(Cache-Aside 30 días + Top 3 por seguidores -> JSON v1.0)"
        )
    )
    parser.add_argument("--pyme-type", required=True, help="Rubro de la PyME (ej. veterinaria)")
    parser.add_argument("--city", required=True, help="Ciudad objetivo (ej. Santiago)")
    parser.add_argument(
        "--mode",
        choices=("both", "posts", "reels"),
        default="both",
        help="Actores de Apify para contenido (default: both)",
    )
    parser.add_argument("--data-dir", default=None, help="Override de INSTAGRAM_DATA_DIR")
    parser.add_argument("--ttl-days", type=int, default=None, help="Override TTL de caché en días")
    parser.add_argument("--max-posts", type=int, default=None, help="Límite de posts por perfil")
    parser.add_argument(
        "--search-limit",
        type=int,
        default=None,
        help="Candidatos evaluados antes de elegir el Top 3",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    raw_args = list(argv) if argv is not None else sys.argv[1:]
    if "--handles" in raw_args:
        sys.stderr.write(
            "El parámetro --handles fue deshabilitado: el módulo funciona únicamente "
            "en modo automático (descubrimiento local Top 3 por seguidores).\n"
        )
        return 2

    parser = _build_parser()
    args = parser.parse_args(raw_args)

    settings = get_settings()
    configure_logging(settings.logs_dir, level=settings.log_level)

    data_dir = Path(args.data_dir) if args.data_dir else settings.instagram_data_dir
    service = InstagramService(
        InstagramStorage(data_dir),
        ttl_days=args.ttl_days,
        max_posts_per_profile=args.max_posts,
        discovery_search_limit=args.search_limit,
    )

    try:
        result = asyncio.run(
            service.get_or_scrape_dataset(
                ScrapeRequest(
                    pyme_type=args.pyme_type,
                    city=args.city,
                    mode=args.mode,
                    wait_for_completion=True,
                )
            )
        )
    except Exception as exc:
        sys.stderr.write(
            json.dumps({"status": "failed", "error": str(exc)}, ensure_ascii=False) + "\n"
        )
        return 1

    sys.stdout.write(result.model_dump_json(indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
