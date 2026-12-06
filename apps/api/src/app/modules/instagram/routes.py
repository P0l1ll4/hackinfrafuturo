"""Endpoints HTTP de Instagram (`/api/v1/instagram`)."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Response, status

from app.modules.instagram.apify_client import ApifyScraperError, CompetitorDiscoveryError
from app.modules.instagram.schemas import (
    CacheIndexEntry,
    NormalizedDatasetV1,
    ScrapeRequest,
    ScrapeResponse,
)
from app.modules.instagram.service import InstagramService, get_instagram_service

router = APIRouter()

InstagramServiceDep = Annotated[InstagramService, Depends(get_instagram_service)]


@router.post("/scrape", response_model=ScrapeResponse)
async def scrape_top_competitors(
    payload: ScrapeRequest,
    service: InstagramServiceDep,
    background: BackgroundTasks,
    response: Response,
) -> ScrapeResponse:
    """Obtiene del caché (30 días) o ejecuta scraping automático Top 3 por `(pyme_type, city)`."""
    try:
        result = await service.get_or_scrape_dataset(payload)
    except CompetitorDiscoveryError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    except ApifyScraperError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc

    if result.status == "in_progress":
        response.status_code = status.HTTP_202_ACCEPTED
        if not payload.wait_for_completion and result.message and "encolado" in result.message:
            background.add_task(
                service.run_background_etl,
                pyme_type=payload.pyme_type,
                city=payload.city,
                mode=payload.mode,
            )
    return result


@router.get("/cache", response_model=dict[str, CacheIndexEntry])
async def list_cache(service: InstagramServiceDep) -> dict[str, CacheIndexEntry]:
    """Lista las entradas activas del índice de caché de 30 días (`cache_index.json`)."""
    return await service.list_cache_index()


@router.get("/datasets/{cache_key}", response_model=NormalizedDatasetV1)
async def get_dataset(cache_key: str, service: InstagramServiceDep) -> NormalizedDatasetV1:
    """Lee directamente un dataset normalizado `v1.0` almacenado localmente."""
    dataset = await service.get_cached_dataset(cache_key)
    if dataset is None:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            f"No existe dataset listo en caché para '{cache_key}'.",
        )
    return dataset
