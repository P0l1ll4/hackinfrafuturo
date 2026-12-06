"""Análisis de las fuentes que las IA citan en una ronda.

Para las páginas más citadas: se descargan, se detecta (con código) si nombran a la marca y a qué
competidores, y Velum clasifica el sitio y propone qué hacer con él.
"""

import asyncio
import logging
from collections import Counter

from app.modules.geo import analyzer
from app.modules.geo.detector import detect
from app.modules.geo.engines import Analyst
from app.modules.geo.schemas import Brand, Citation, ResponseDetail, Source
from app.modules.geo.web import fetch, parse_html

logger = logging.getLogger(__name__)


def top_cited(responses: list[ResponseDetail], limit: int) -> list[tuple[Citation, int]]:
    """Las URLs más citadas (cada URL cuenta una vez por respuesta)."""
    counts: Counter[str] = Counter()
    first: dict[str, Citation] = {}
    for r in responses:
        for c in {c.url: c for c in r.citations}.values():
            counts[c.url] += 1
            first.setdefault(c.url, c)
    return [(first[url], n) for url, n in counts.most_common(limit)]


async def analyze_sources(
    analyst: Analyst,
    brand: Brand,
    round_id: str,
    responses: list[ResponseDetail],
    extra_competitors: list[str],
    limit: int,
    concurrency: int = 4,
) -> list[Source]:
    competitors = list(dict.fromkeys([*brand.competitors, *extra_competitors]))
    semaphore = asyncio.Semaphore(concurrency)

    async def one(citation: Citation, times: int) -> Source:
        source = Source(
            round_id=round_id,
            url=citation.url,
            domain=citation.domain,
            title=citation.title,
            times_cited=times,
        )
        async with semaphore:
            try:
                page = await fetch(citation.url)
                if page.status >= 400:
                    raise RuntimeError(f"HTTP {page.status}")
                parsed = parse_html(page.html)
                source.final_url, source.fetched = page.url, True
                source.title = parsed.title or source.title
                found = detect(parsed.text, brand.name, brand.aliases, competitors)
                source.mentions_brand = any(m.is_own for m in found)
                source.brands_mentioned = [m.brand for m in found]

                result = await analyzer.analyze_source(
                    analyst,
                    brand,
                    page.url,
                    source.title,
                    parsed.text,
                    source.mentions_brand,
                    source.brands_mentioned,
                )
                source.site_type = result.site_type
                source.summary = result.summary
                source.opportunity = result.opportunity
            except Exception as exc:  # una fuente ilegible no detiene el análisis
                logger.info("No se pudo analizar la fuente %s: %s", citation.url, exc)
                source.error = f"{type(exc).__name__}: {exc}"
        return source

    sources = await asyncio.gather(*(one(c, n) for c, n in top_cited(responses, limit)))
    return sorted(sources, key=lambda s: s.times_cited, reverse=True)
