"""Ejecución de una ronda.

1. Cada pregunta × motor × repetición se le hace a la IA (como un usuario real).
2. En cada respuesta, Velum identifica todas las marcas nombradas (también competidores nuevos)
   y su tono; las posiciones se calculan con código sobre el texto.
3. Al terminar: se leen y analizan las fuentes más citadas, y Velum genera el diagnóstico de
   brechas y las recomendaciones (usando también la última auditoría de la web, si existe).
"""

import asyncio
import logging

from app.modules.geo import analyzer
from app.modules.geo.detector import detect, same_brand
from app.modules.geo.engines import Analyst, Engine
from app.modules.geo.schemas import (
    Audit,
    Brand,
    EngineResponse,
    Insight,
    Mention,
    Recommendation,
    RoundStatus,
    now,
)
from app.modules.geo.service import get_brand, get_round, list_prompts, responses_with_mentions
from app.modules.geo.sources import analyze_sources
from app.modules.geo.store import JsonStore

logger = logging.getLogger(__name__)


async def run_round(
    store: JsonStore,
    engines: dict[str, Engine],
    analyst: Analyst,
    round_id: str,
    concurrency: int = 3,
    max_sources: int = 12,
) -> None:
    round_ = await get_round(store, round_id)
    if round_ is None:
        logger.warning("Ronda %s no encontrada", round_id)
        return

    await store.update("rounds", round_id, status=RoundStatus.RUNNING)
    try:
        brand = await get_brand(store, round_.brand_id)
        if brand is None:
            raise RuntimeError(f"Marca {round_.brand_id} no encontrada")
        prompts = await list_prompts(store, brand.id)
        # Un límite por motor: cada proveedor tiene su propio límite de peticiones.
        semaphores = {name: asyncio.Semaphore(concurrency) for name in round_.engines}

        async def ask_once(engine_name: str, prompt_id: str, text: str, attempt: int) -> None:
            async with semaphores[engine_name]:
                response = await _ask(
                    engines.get(engine_name), engine_name, round_id, prompt_id, text, attempt
                )
                mentions = await _mentions(analyst, brand, response)
            await store.insert("responses", response.model_dump(mode="json"))
            await store.insert_many("mentions", [m.model_dump(mode="json") for m in mentions])
            await store.increment("rounds", round_id, "completed_queries")

        await asyncio.gather(
            *(
                ask_once(engine_name, p.id, p.text, attempt)
                for engine_name in round_.engines
                for p in prompts
                for attempt in range(1, round_.repetitions + 1)
            )
        )

        await store.update("rounds", round_id, status=RoundStatus.ANALYZING)
        await run_analysis(store, analyst, round_id, max_sources)
        await store.update(
            "rounds", round_id, status=RoundStatus.COMPLETED, finished_at=now().isoformat()
        )
    except Exception as exc:
        logger.exception("La ronda %s falló", round_id)
        await store.update(
            "rounds",
            round_id,
            status=RoundStatus.FAILED,
            error=str(exc),
            finished_at=now().isoformat(),
        )


async def run_analysis(
    store: JsonStore, analyst: Analyst, round_id: str, max_sources: int = 12
) -> Insight:
    """Fuentes + brechas + recomendaciones. Si falla, se guarda el error sin tumbar la ronda."""
    insight = Insight(round_id=round_id)
    recommendations: list[Recommendation] = []
    try:
        round_ = await get_round(store, round_id)
        brand = await get_brand(store, round_.brand_id) if round_ else None
        if round_ is None or brand is None:
            raise RuntimeError("Ronda o marca no encontrada")

        prompts = await list_prompts(store, brand.id)
        responses = await responses_with_mentions(store, round_id)
        if not any(r.text for r in responses):
            raise RuntimeError("No hay respuestas válidas que analizar")

        # 1) Fuentes citadas (se rehacen si se relanza el análisis)
        discovered = sorted({m.brand for r in responses for m in r.mentions if m.discovered})
        sources = await analyze_sources(
            analyst, brand, round_id, responses, discovered, limit=max_sources
        )
        await store.delete_where("sources", round_id=round_id)
        await store.insert_many("sources", [s.model_dump(mode="json") for s in sources])

        # 2) Diagnóstico y 3) recomendaciones
        gaps = await analyzer.analyze_gaps(analyst, brand, prompts, responses, sources)
        insight.overall, insight.gaps = gaps.overall, gaps.gaps

        audits = await store.list("audits", brand_id=brand.id)
        audit = Audit(**max(audits, key=lambda a: a["created_at"])) if audits else None
        result = await analyzer.recommend(analyst, brand, prompts, gaps, sources, audit)
        recommendations = [
            Recommendation(round_id=round_id, insight_id=insight.id, **r.model_dump())
            for r in result.recommendations
        ]
    except Exception as exc:
        logger.exception("Falló el análisis de la ronda %s", round_id)
        insight.error = str(exc)

    await store.insert("insights", insight.model_dump(mode="json"))
    await store.insert_many("recommendations", [r.model_dump(mode="json") for r in recommendations])
    return insight


async def _ask(
    engine: Engine | None,
    engine_name: str,
    round_id: str,
    prompt_id: str,
    text: str,
    attempt: int,
) -> EngineResponse:
    base = {"round_id": round_id, "prompt_id": prompt_id, "engine": engine_name, "attempt": attempt}
    if engine is None:
        return EngineResponse(**base, error=f"Motor '{engine_name}' no configurado")
    try:
        answer = await engine.ask(text)
        return EngineResponse(**base, text=answer.text, citations=answer.citations)
    except Exception as exc:  # un intento fallido no detiene la ronda
        logger.exception("Fallo consultando %s (ronda %s)", engine_name, round_id)
        return EngineResponse(**base, error=f"{type(exc).__name__}: {exc}")


async def _mentions(analyst: Analyst, brand: Brand, response: EngineResponse) -> list[Mention]:
    """Marcas nombradas en la respuesta: las de la lista y las que descubre Velum."""
    if not response.text:
        return []
    known_terms = [brand.name, *brand.aliases, *brand.competitors]

    sentiments: dict[str, analyzer.BrandSentiment] = {}
    discovered: list[str] = []
    try:
        result = await analyzer.analyze_brands(
            analyst, response.text, [brand.name, *brand.competitors]
        )
        for item in result.brands:
            sentiments[item.brand] = item
            if not any(same_brand(item.brand, t) for t in known_terms):
                discovered.append(item.brand)
    except Exception:  # sin análisis seguimos con la detección por código
        logger.exception("Falló el análisis de marcas de la respuesta %s", response.id)

    # Las posiciones salen del texto: si la IA "ve" una marca que no está escrita, no cuenta.
    detected = detect(response.text, brand.name, brand.aliases, [*brand.competitors, *discovered])
    mentions = []
    for d in detected:
        mention = Mention(response_id=response.id, **vars(d), discovered=d.brand in discovered)
        terms = [brand.name, *brand.aliases] if d.is_own else [d.brand]
        match = next(
            (s for name, s in sentiments.items() if any(same_brand(name, t) for t in terms)), None
        )
        if match:
            mention.sentiment, mention.sentiment_reason = match.sentiment, match.reason
        mentions.append(mention)
    return mentions
