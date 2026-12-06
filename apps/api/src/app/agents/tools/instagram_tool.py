"""Tool estandarizado de scraping automático de Instagram (Top 3 competidores + caché 30 días)."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from app.agents.tools.base import AgentTool
from app.modules.instagram.schemas import ScrapeMode, ScrapeRequest
from app.modules.instagram.service import InstagramService, get_instagram_service


class InstagramTopCompetitorsInput(BaseModel):
    pyme_type: str = Field(
        min_length=1,
        max_length=120,
        description="Rubro o categoría de la PyME (ej. 'veterinaria', 'panadería', 'dentista').",
    )
    city: str = Field(
        min_length=1,
        max_length=120,
        description="Ciudad o comuna objetivo (ej. 'Santiago', 'Viña del Mar').",
    )
    mode: ScrapeMode = Field(
        default="both",
        description="Tipo de contenido a extraer: 'both' (posts y reels), 'posts' o 'reels'.",
    )


class InstagramCompetitorsTool(AgentTool[InstagramTopCompetitorsInput]):
    """Expone el módulo de scraping automático de Instagram como tool para el agente de IA."""

    name = "instagram_scrape_top_competitors"
    description = (
        "Descubre automáticamente en Instagram el Top 3 de cuentas locales con más seguidores "
        "para un rubro (pyme_type) y ciudad (city), descarga sus publicaciones recientes y retorna "
        "un dataset normalizado v1.0 con métricas de engagement usando caché local de 30 días."
    )
    args_schema = InstagramTopCompetitorsInput

    def __init__(self, service: InstagramService | None = None) -> None:
        self._service = service

    async def execute(self, args: InstagramTopCompetitorsInput) -> dict[str, Any]:
        service = self._service or get_instagram_service()
        response = await service.get_or_scrape_dataset(
            ScrapeRequest(
                pyme_type=args.pyme_type,
                city=args.city,
                mode=args.mode,
                wait_for_completion=True,
            )
        )
        return response.model_dump(mode="json")
