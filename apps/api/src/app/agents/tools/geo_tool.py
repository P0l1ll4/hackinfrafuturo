"""Tools estandarizados del módulo GEO (visibilidad en IA y auditoría técnica web)."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from app.agents.tools.base import AgentTool
from app.core.config import get_settings
from app.modules.geo import service as geo_service
from app.modules.geo.audit import run_audit
from app.modules.geo.detector import normalize
from app.modules.geo.engines import Analyst, Engine, get_analyst, get_engines
from app.modules.geo.report import build_report
from app.modules.geo.schemas import Brand, BrandCreate, BrandUpdate, PromptCreate
from app.modules.geo.store import JsonStore, get_store
from app.modules.geo.tasks import run_round


class GeoAnalysisInput(BaseModel):
    brand_name: str = Field(
        min_length=1,
        max_length=200,
        description="Nombre de la marca o PyME a evaluar en motores de IA.",
    )
    prompts: list[str] = Field(
        min_length=1,
        max_length=10,
        description="Lista de preguntas reales que haría un cliente potencial a una IA.",
    )
    aliases: list[str] = Field(
        default_factory=list,
        description="Formas alternativas de escribir el nombre de la marca.",
    )
    competitors: list[str] = Field(
        default_factory=list,
        description="Nombres de competidores conocidos a monitorear.",
    )
    website: str | None = Field(
        default=None,
        description="URL del sitio web de la marca (opcional, ej. 'https://mimarca.cl').",
    )
    repetitions: int = Field(
        default=1,
        ge=1,
        le=5,
        description="Repeticiones por pregunta y motor (default: 1 para ahorrar cuota).",
    )
    engines: list[str] | None = Field(
        default=None,
        description="Motores específicos a consultar (si se omite, usa todos los configurados).",
    )
    include_website_audit: bool = Field(
        default=True,
        description="Si es True y existe `website`, ejecuta también la auditoría técnica GEO.",
    )


class GeoAnalysisTool(AgentTool[GeoAnalysisInput]):
    """Ejecuta un análisis GEO completo (ronda + fuentes + brechas + recomendaciones + informe)."""

    name = "geo_analyze_brand"
    description = (
        "Ejecuta un análisis GEO completo para una PyME: consulta motores de IA con búsqueda web "
        "usando preguntas de clientes, mide tasa de aparición, posición promedio, share of voice, "
        "competidores descubiertos, fuentes citadas, auditoría técnica opcional, brechas y "
        "recomendaciones priorizadas."
    )
    args_schema = GeoAnalysisInput

    def __init__(
        self,
        *,
        store: JsonStore | None = None,
        engines: dict[str, Engine] | None = None,
        analyst: Analyst | None = None,
    ) -> None:
        self._store = store
        self._engines = engines
        self._analyst = analyst

    async def _get_or_create_brand(self, store: JsonStore, args: GeoAnalysisInput) -> Brand:
        target_norm = normalize(args.brand_name)
        existing = next(
            (b for b in await geo_service.list_brands(store) if normalize(b.name) == target_norm),
            None,
        )
        if existing is None:
            return await geo_service.create_brand(
                store,
                BrandCreate(
                    name=args.brand_name,
                    aliases=args.aliases,
                    competitors=args.competitors,
                    website=args.website,
                ),
            )

        merged_aliases = list(dict.fromkeys([*existing.aliases, *args.aliases]))
        merged_competitors = list(dict.fromkeys([*existing.competitors, *args.competitors]))
        website = args.website or existing.website
        return await geo_service.update_brand(
            store,
            existing.id,
            BrandUpdate(
                aliases=merged_aliases,
                competitors=merged_competitors,
                website=website,
            ),
        )

    async def _ensure_prompts(self, store: JsonStore, brand_id: str, prompts: list[str]) -> None:
        existing = await geo_service.list_prompts(store, brand_id)
        existing_norm = {normalize(p.text) for p in existing}
        for text in prompts:
            cleaned = text.strip()
            if len(cleaned) >= 3 and normalize(cleaned) not in existing_norm:
                await geo_service.create_prompt(store, brand_id, PromptCreate(text=cleaned))
                existing_norm.add(normalize(cleaned))

    async def execute(self, args: GeoAnalysisInput) -> dict[str, Any]:
        store = self._store or get_store()
        available_engines = self._engines if self._engines is not None else get_engines()
        analyst = self._analyst if self._analyst is not None else get_analyst()
        settings = get_settings()

        selected = list(dict.fromkeys(args.engines)) if args.engines else list(available_engines)
        if not selected:
            raise RuntimeError(
                "No hay motores GEO con búsqueda configurados: falta TAVILY_API_KEY "
                "(o GEMINI_API_KEY con GEMINI_SEARCH=true)."
            )
        if unknown := [e for e in selected if e not in available_engines]:
            raise ValueError(
                f"Motores GEO no disponibles: {unknown}. Disponibles: {list(available_engines)}"
            )

        brand = await self._get_or_create_brand(store, args)
        await self._ensure_prompts(store, brand.id, args.prompts)

        audit_result = None
        if args.include_website_audit and brand.website:
            audit_result = await geo_service.save_audit(
                store,
                await run_audit(brand.id, brand.website),
            )

        round_ = await geo_service.create_round(
            store,
            brand.id,
            args.repetitions,
            selected,
            settings.geo_max_queries_per_round,
        )
        await run_round(
            store,
            available_engines,
            analyst,
            round_.id,
            settings.geo_concurrency,
            settings.geo_max_sources,
        )

        final_round = await geo_service.get_round(store, round_.id)
        summary = await geo_service.get_round_summary(store, round_.id)
        insight = await geo_service.get_latest_insight(store, round_.id)
        sources = await geo_service.list_sources(store, round_.id)
        latest_audit = audit_result or await geo_service.get_latest_audit(store, brand.id)

        report_markdown = (
            build_report(brand, summary, insight, sources, latest_audit)
            if summary is not None
            else ""
        )

        return {
            "brand": brand.model_dump(mode="json"),
            "round": final_round.model_dump(mode="json") if final_round else None,
            "summary": summary.model_dump(mode="json") if summary else None,
            "insights": insight.model_dump(mode="json") if insight else None,
            "sources": [s.model_dump(mode="json") for s in sources],
            "audit": latest_audit.model_dump(mode="json") if latest_audit else None,
            "report_markdown": report_markdown,
        }


class GeoWebsiteAuditInput(BaseModel):
    website: str = Field(
        min_length=3,
        max_length=500,
        description="URL o dominio del sitio web a auditar (ej. 'https://vet.cl').",
    )
    brand_id: str = Field(
        default="standalone",
        description="Identificador opcional de la marca asociada a la auditoría.",
    )


class GeoWebsiteAuditTool(AgentTool[GeoWebsiteAuditInput]):
    """Auditoría técnica GEO gratuita de un sitio web (robots.txt, schema.org, contenido)."""

    name = "geo_audit_website"
    description = (
        "Revisa gratis (sin gastar tokens de IA) si los buscadores e IA pueden leer y entender "
        "el sitio web de una PyME: robots.txt, schema.org JSON-LD, metadatos, contenido y llms.txt."
    )
    args_schema = GeoWebsiteAuditInput

    async def execute(self, args: GeoWebsiteAuditInput) -> dict[str, Any]:
        audit = await run_audit(args.brand_id, args.website)
        return audit.model_dump(mode="json")
