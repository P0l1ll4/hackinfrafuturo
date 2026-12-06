"""Tool estandarizado de Google Maps (Perfiles de competidores + Reseñas 24m + TTL 7d)."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from app.agents.tools.base import AgentTool
from app.modules.gmaps.schemas import GmapsAnalyzeRequest
from app.modules.gmaps.service import GmapsService, get_gmaps_service


class GmapsCompetitorsInput(BaseModel):
    pyme_type: str = Field(
        min_length=1,
        max_length=120,
        description="Rubro de la PyME (ej. 'veterinaria', 'restaurante', 'peluquería').",
    )
    city: str = Field(
        min_length=1,
        max_length=120,
        description="Ciudad y país objetivo (ej. 'Valparaíso, Chile', 'Viña del Mar, Chile').",
    )
    client_name: str | None = Field(
        default=None,
        max_length=200,
        description="Nombre opcional de la pyme cliente para comparar su perfil con el mercado.",
    )
    client_place_id: str | None = Field(
        default=None,
        description="place_id opcional de Google Maps de la pyme cliente.",
    )
    max_competitors: int = Field(
        default=5,
        ge=1,
        le=20,
        description="Cantidad máxima de competidores locales a analizar (default: 5).",
    )
    max_reviews_per_place: int = Field(
        default=50,
        ge=1,
        le=300,
        description="Máximo de reseñas recientes (ventana 24 meses) por local.",
    )


class GmapsCompetitorsTool(AgentTool[GmapsCompetitorsInput]):
    """Expone el módulo de Google Maps como tool estándar para el agente de IA."""

    name = "gmaps_analyze_competitors"
    description = (
        "Descubre competidores locales en Google Maps filtrados por rubro, obtiene sus perfiles "
        "completos (rating, fotos, horarios, web, respuestas del dueño y posición en Maps), "
        "recolecta reseñas de los últimos 24 meses sin autor y con PII enmascarado (Ley 21.719), "
        "detecta rachas sospechosas de reseñas 5★ y aplica caché local de 7 días por local."
    )
    args_schema = GmapsCompetitorsInput

    def __init__(self, service: GmapsService | None = None) -> None:
        self._service = service

    async def execute(self, args: GmapsCompetitorsInput) -> dict[str, Any]:
        service = self._service or get_gmaps_service()
        response = await service.analyze_competitors(
            GmapsAnalyzeRequest(
                pyme_type=args.pyme_type,
                city=args.city,
                client_name=args.client_name,
                client_place_id=args.client_place_id,
                max_competitors=args.max_competitors,
                max_reviews_per_place=args.max_reviews_per_place,
                force_refresh=False,
            )
        )
        return response.model_dump(mode="json")
