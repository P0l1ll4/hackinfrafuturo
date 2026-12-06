from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Response, status
from fastapi.responses import PlainTextResponse

from app.core.config import get_settings
from app.modules.geo import service
from app.modules.geo.audit import run_audit
from app.modules.geo.engines import ENGINE_DESCRIPTIONS, Analyst, Engine, get_analyst, get_engines
from app.modules.geo.report import build_report
from app.modules.geo.schemas import (
    Audit,
    Brand,
    BrandCreate,
    BrandUpdate,
    EngineInfo,
    HistoryPoint,
    InsightDetail,
    Prompt,
    PromptCreate,
    Round,
    RoundDetail,
    RoundStatus,
    RoundSummary,
    Source,
)
from app.modules.geo.store import JsonStore, get_store
from app.modules.geo.tasks import run_analysis, run_round

router = APIRouter()

StoreDep = Annotated[JsonStore, Depends(get_store)]


def _engines() -> dict[str, Engine]:
    return get_engines()


def _analyst() -> Analyst:
    try:
        return get_analyst()
    except RuntimeError as exc:  # falta la clave de Velum
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc


EnginesDep = Annotated[dict[str, Engine], Depends(_engines)]
AnalystDep = Annotated[Analyst, Depends(_analyst)]


async def _brand_or_404(store: JsonStore, brand_id: str) -> Brand:
    brand = await service.get_brand(store, brand_id)
    if brand is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Marca no encontrada")
    return brand


# ---------- Marcas ----------


@router.post("/brands", response_model=Brand, status_code=status.HTTP_201_CREATED)
async def create_brand(data: BrandCreate, store: StoreDep) -> Brand:
    return await service.create_brand(store, data)


@router.get("/brands", response_model=list[Brand])
async def list_brands(store: StoreDep) -> list[Brand]:
    return await service.list_brands(store)


@router.get("/brands/{brand_id}", response_model=Brand)
async def get_brand(brand_id: str, store: StoreDep) -> Brand:
    return await _brand_or_404(store, brand_id)


@router.patch("/brands/{brand_id}", response_model=Brand)
async def update_brand(brand_id: str, data: BrandUpdate, store: StoreDep) -> Brand:
    """Edita la marca (p. ej. añadir a la lista un competidor descubierto)."""
    await _brand_or_404(store, brand_id)
    return await service.update_brand(store, brand_id, data)


@router.delete("/brands/{brand_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_brand(brand_id: str, store: StoreDep) -> Response:
    """Borra la marca con sus preguntas, rondas y análisis."""
    await _brand_or_404(store, brand_id)
    await service.delete_brand(store, brand_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/brands/{brand_id}/history", response_model=list[HistoryPoint])
async def get_history(brand_id: str, store: StoreDep) -> list[HistoryPoint]:
    """Evolución ronda a ronda: ¿estás apareciendo más?"""
    await _brand_or_404(store, brand_id)
    return await service.get_history(store, brand_id)


# ---------- Auditoría de la web ----------


@router.post("/brands/{brand_id}/audit", response_model=Audit, status_code=status.HTTP_201_CREATED)
async def audit_website(brand_id: str, store: StoreDep) -> Audit:
    """Revisa si las IA pueden leer y entender la web de la marca (gratis, sin IA)."""
    brand = await _brand_or_404(store, brand_id)
    if not brand.website:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "La marca no tiene web: añádela con PATCH /brands/{id}"
        )
    return await service.save_audit(store, await run_audit(brand.id, brand.website))


@router.get("/brands/{brand_id}/audit", response_model=Audit)
async def get_audit(brand_id: str, store: StoreDep) -> Audit:
    await _brand_or_404(store, brand_id)
    audit = await service.get_latest_audit(store, brand_id)
    if audit is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Aún no hay auditoría de esta marca")
    return audit


# ---------- Preguntas ----------


@router.post(
    "/brands/{brand_id}/prompts", response_model=Prompt, status_code=status.HTTP_201_CREATED
)
async def create_prompt(brand_id: str, data: PromptCreate, store: StoreDep) -> Prompt:
    await _brand_or_404(store, brand_id)
    return await service.create_prompt(store, brand_id, data)


@router.get("/brands/{brand_id}/prompts", response_model=list[Prompt])
async def list_prompts(brand_id: str, store: StoreDep) -> list[Prompt]:
    await _brand_or_404(store, brand_id)
    return await service.list_prompts(store, brand_id)


@router.put("/prompts/{prompt_id}", response_model=Prompt)
async def update_prompt(prompt_id: str, data: PromptCreate, store: StoreDep) -> Prompt:
    if await service.get_prompt(store, prompt_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Pregunta no encontrada")
    return await service.update_prompt(store, prompt_id, data)


@router.delete("/prompts/{prompt_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_prompt(prompt_id: str, store: StoreDep) -> Response:
    if await service.get_prompt(store, prompt_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Pregunta no encontrada")
    await service.delete_prompt(store, prompt_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ---------- Motores ----------


@router.get("/engines", response_model=list[EngineInfo])
async def list_engines(engines: EnginesDep) -> list[EngineInfo]:
    """Motores configurados (con clave en el .env) que se pueden usar en una ronda."""

    return [EngineInfo(name=n, description=ENGINE_DESCRIPTIONS.get(n, n)) for n in engines]


# ---------- Rondas ----------


@router.post(
    "/brands/{brand_id}/rounds", response_model=Round, status_code=status.HTTP_202_ACCEPTED
)
async def create_round(
    brand_id: str,
    store: StoreDep,
    background: BackgroundTasks,
    engines: EnginesDep,
    analyst: AnalystDep,
    repetitions: Annotated[int, Query(ge=1, le=10)] = 3,
    engine: Annotated[
        list[str] | None,
        Query(description="Motores a usar (repetible). Por defecto, todos los configurados."),
    ] = None,
) -> Round:
    """Lanza una ronda en segundo plano. Consulta su estado con GET /rounds/{id}."""
    await _brand_or_404(store, brand_id)
    selected = list(dict.fromkeys(engine)) if engine else list(engines)
    if not selected:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "No hay motores con búsqueda configurados: falta TAVILY_API_KEY "
            "(o GEMINI_API_KEY con GEMINI_SEARCH=true)",
        )
    if unknown := [e for e in selected if e not in engines]:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            f"Motores no disponibles: {unknown}. Disponibles: {list(engines)}",
        )
    settings = get_settings()
    try:
        round_ = await service.create_round(
            store, brand_id, repetitions, selected, settings.geo_max_queries_per_round
        )
    except (service.NoPromptsError, service.QuotaError) as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc

    background.add_task(
        run_round,
        store,
        engines,
        analyst,
        round_.id,
        settings.geo_concurrency,
        settings.geo_max_sources,
    )
    return round_


@router.get("/brands/{brand_id}/rounds", response_model=list[Round])
async def list_rounds(brand_id: str, store: StoreDep) -> list[Round]:
    await _brand_or_404(store, brand_id)
    return await service.list_rounds(store, brand_id)


@router.get("/rounds/{round_id}", response_model=RoundDetail)
async def get_round(round_id: str, store: StoreDep) -> RoundDetail:
    detail = await service.get_round_detail(store, round_id)
    if detail is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Ronda no encontrada")
    return detail


@router.get("/rounds/{round_id}/summary", response_model=RoundSummary)
async def get_round_summary(round_id: str, store: StoreDep) -> RoundSummary:
    summary = await service.get_round_summary(store, round_id)
    if summary is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Ronda no encontrada")
    return summary


@router.get("/rounds/{round_id}/sources", response_model=list[Source])
async def get_sources(round_id: str, store: StoreDep) -> list[Source]:
    """Webs que citan las IA: si te nombran, a qué competidores, y qué hacer con cada una."""
    if await service.get_round(store, round_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Ronda no encontrada")
    return await service.list_sources(store, round_id)


@router.get("/rounds/{round_id}/report", response_class=PlainTextResponse)
async def get_report(round_id: str, store: StoreDep) -> PlainTextResponse:
    """Informe en Markdown listo para entregar al cliente."""
    summary = await service.get_round_summary(store, round_id)
    round_ = await service.get_round(store, round_id)
    if summary is None or round_ is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Ronda no encontrada")
    brand = await _brand_or_404(store, round_.brand_id)
    report = build_report(
        brand,
        summary,
        await service.get_latest_insight(store, round_id),
        await service.list_sources(store, round_id),
        await service.get_latest_audit(store, brand.id),
    )
    return PlainTextResponse(report, media_type="text/markdown; charset=utf-8")


# ---------- Diagnóstico y recomendaciones ----------


@router.get("/rounds/{round_id}/insights", response_model=InsightDetail)
async def get_insights(round_id: str, store: StoreDep) -> InsightDetail:
    """Análisis de brechas + recomendaciones de la ronda (el más reciente)."""
    if await service.get_round(store, round_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Ronda no encontrada")
    insight = await service.get_latest_insight(store, round_id)
    if insight is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "La ronda aún no tiene análisis")
    return insight


@router.post("/rounds/{round_id}/insights", status_code=status.HTTP_202_ACCEPTED)
async def rerun_insights(
    round_id: str,
    store: StoreDep,
    background: BackgroundTasks,
    analyst: AnalystDep,
) -> dict[str, str]:
    """Vuelve a generar el análisis (p. ej. si falló). No repite las preguntas."""
    round_ = await service.get_round(store, round_id)
    if round_ is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Ronda no encontrada")
    if round_.status != RoundStatus.COMPLETED:
        raise HTTPException(status.HTTP_409_CONFLICT, "La ronda todavía no ha terminado")
    background.add_task(run_analysis, store, analyst, round_id, get_settings().geo_max_sources)
    return {"status": "accepted"}
