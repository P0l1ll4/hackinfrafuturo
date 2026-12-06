"""Endpoints HTTP de Google Maps (`/api/v1/gmaps`)."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status

from app.modules.gmaps.apify_client import GmapsCollectorError, GmapsNoPlacesFoundError
from app.modules.gmaps.matching import ClientNotConfirmedError
from app.modules.gmaps.schemas import (
    Client,
    GmapsAnalyzeRequest,
    GmapsAnalyzeResponse,
    GmapsManualRefreshRequest,
    GmapsManualRefreshResponse,
    PlaceProfile,
    Review,
)
from app.modules.gmaps.service import GmapsService, get_gmaps_service

router = APIRouter()

GmapsServiceDep = Annotated[GmapsService, Depends(get_gmaps_service)]


@router.post("/analyze", response_model=GmapsAnalyzeResponse)
async def analyze_competitors(
    payload: GmapsAnalyzeRequest,
    service: GmapsServiceDep,
) -> GmapsAnalyzeResponse:
    """Descubre competidores, captura perfiles de Maps y reseñas de 24 meses (TTL 7 días).

    Si la pyme cliente no queda confirmada no hay informe: 409 con opciones si es ambigua y
    404 si no se encontró.
    """
    try:
        return await service.analyze_competitors(payload)
    except ClientNotConfirmedError as exc:
        code = (
            status.HTTP_409_CONFLICT
            if exc.result.status == "ambiguous"
            else status.HTTP_404_NOT_FOUND
        )
        raise HTTPException(code, exc.result.model_dump(mode="json")) from exc
    except GmapsNoPlacesFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    except GmapsCollectorError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc


@router.post("/refresh", response_model=GmapsManualRefreshResponse)
async def manual_refresh(
    payload: GmapsManualRefreshRequest,
    service: GmapsServiceDep,
) -> GmapsManualRefreshResponse:
    """Refresco manual respetando el límite mínimo de 24 horas por local."""
    try:
        return await service.manual_refresh(payload)
    except KeyError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    except GmapsCollectorError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc


@router.get("/clients", response_model=list[Client])
async def list_clients(service: GmapsServiceDep) -> list[Client]:
    """Lista las pymes clientes registradas y su día semanal asignado de refresco."""
    return await service.list_clients()


@router.get("/places", response_model=list[PlaceProfile])
async def list_places(service: GmapsServiceDep) -> list[PlaceProfile]:
    """Lista los perfiles de Google Maps almacenados en caché local."""
    return await service.list_places()


@router.get("/places/{place_id}/reviews", response_model=list[Review])
async def get_place_reviews(place_id: str, service: GmapsServiceDep) -> list[Review]:
    """Retorna las reseñas (ventana 24 meses, sin autor, PII enmascarado) de un local."""
    reviews = await service.get_place_reviews(place_id)
    if reviews is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"Local '{place_id}' no encontrado.")
    return reviews
