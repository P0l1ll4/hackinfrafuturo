"""Tool estandarizado de Google Maps (Perfiles de competidores + Reseñas 24m + TTL 7d)."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from app.agents.tools.base import AgentTool
from app.modules.gmaps.matching import ClientNotConfirmedError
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
        description="place_id de Google Maps de la pyme cliente, si se conoce.",
    )
    client_maps_url: str | None = Field(
        default=None,
        max_length=2000,
        description="Link de Google Maps de la pyme cliente, tal cual (sirve maps.app.goo.gl).",
    )
    client_location: str | None = Field(
        default=None,
        max_length=200,
        description="Dirección o barrio de la pyme cliente, si lo dio, para afinar la búsqueda.",
    )
    client_choice: str | None = Field(
        default=None,
        max_length=200,
        description=(
            "Respuesta del cliente, tal cual, a las opciones numeradas de su negocio en Maps "
            "('2', 'la de Reñaca', el nombre)."
        ),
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
        "detecta rachas sospechosas de reseñas 5★ y aplica caché local de 7 días por local. "
        "Antes confirma cuál es la ficha de la pyme cliente: si el resultado trae "
        "status='ambiguous', el cliente debe elegir una de las opciones (candidates) y se vuelve "
        "a llamar con client_choice=<su respuesta>; si trae status='not_found', se le pide el "
        "link de Maps (client_maps_url) o la dirección (client_location). En esos dos casos no "
        "hay informe."
    )
    args_schema = GmapsCompetitorsInput

    def __init__(self, service: GmapsService | None = None) -> None:
        self._service = service

    async def execute(self, args: GmapsCompetitorsInput) -> dict[str, Any]:
        service = self._service or get_gmaps_service()
        try:
            response = await service.analyze_competitors(
                GmapsAnalyzeRequest(
                    pyme_type=args.pyme_type,
                    city=args.city,
                    client_name=args.client_name,
                    client_place_id=args.client_place_id,
                    client_maps_url=args.client_maps_url,
                    client_location=args.client_location,
                    client_choice=args.client_choice,
                    max_competitors=args.max_competitors,
                    max_reviews_per_place=args.max_reviews_per_place,
                    force_refresh=False,
                )
            )
        except ClientNotConfirmedError as exc:
            return exc.result.model_dump(mode="json")
        return response.model_dump(mode="json")
