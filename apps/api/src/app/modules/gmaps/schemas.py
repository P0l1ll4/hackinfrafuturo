"""Modelos Pydantic v2 del dominio Google Maps (perfiles, reseñas sin autor y benchmarks)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

JobType = Literal["discovery", "reviews_backfill", "reviews_delta", "manual_refresh"]
JobStatus = Literal["queued", "running", "completed", "failed", "skipped"]
MatchMethod = Literal["link", "place_id", "choice", "stored", "cache", "search"]


def new_id() -> str:
    return str(uuid.uuid4())


def utc_now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class OpeningHourEntry(BaseModel):
    day: str
    hours: str


class PlaceProfile(BaseModel):
    """Perfil de un local en Google Maps (`places`, clave `place_id`)."""

    place_id: str
    name: str
    url: str | None = None
    address: str | None = None
    lat: float | None = None
    lng: float | None = None
    primary_category: str | None = None
    categories: list[str] = Field(default_factory=list)
    rating: float = Field(default=0.0, ge=0.0, le=5.0)
    reviews_count: int = Field(default=0, ge=0)
    photos_count: int = Field(default=0, ge=0)
    opening_hours: list[OpeningHourEntry] = Field(default_factory=list)
    website: str | None = None
    phone: str | None = None
    attributes: dict[str, Any] = Field(default_factory=dict)
    maps_rank_position: int | None = Field(default=None, ge=1)
    last_synced_at: str | None = None
    last_manual_refresh_at: str | None = None
    last_reviews_count_synced: int | None = Field(default=None, ge=0)


class Review(BaseModel):
    """Reseña de Google Maps (`reviews`, clave `review_id`) — estrictamente sin autor."""

    review_id: str
    place_id: str
    stars: int = Field(ge=1, le=5)
    text: str = ""
    language: str | None = None
    published_at: str
    edited_at: str | None = None
    owner_response: str | None = None
    owner_response_at: str | None = None
    first_seen_at: str
    last_seen_at: str
    suspicious_burst_flagged: bool = False


class MatchCandidate(BaseModel):
    """Ficha de Maps que podría ser la pyme cliente, con su puntaje de emparejamiento."""

    place_id: str
    name: str
    address: str | None = None
    rating: float = 0.0
    score: float = Field(ge=0.0, le=100.0)


class ClientMatch(BaseModel):
    """Ficha de Maps confirmada como la pyme cliente y cómo se llegó a ella."""

    place_id: str
    name: str
    address: str | None = None
    score: float | None = None
    method: MatchMethod


class Client(BaseModel):
    """PyME cliente registrada (`clients`, clave `client_id`)."""

    client_id: str = Field(default_factory=new_id)
    name: str
    place_id: str | None = None
    pyme_type: str
    city: str
    radius_meters: int = Field(default=3000, ge=100)
    refresh_weekday: int = Field(ge=0, le=6)
    created_at: str = Field(default_factory=utc_now_iso)
    # Opciones mostradas al cliente cuando su nombre calza con varias fichas.
    pending_candidates: list[MatchCandidate] = Field(default_factory=list)
    pending_expires_at: str | None = None


class ClientCompetitor(BaseModel):
    """Relación cliente-competidor (`client_competitors`, clave `(client_id, place_id)`)."""

    client_id: str
    place_id: str
    distance_meters: float | None = Field(default=None, ge=0.0)
    maps_rank_position: int | None = Field(default=None, ge=1)
    active: bool = True


class RefreshJob(BaseModel):
    """Registro de trabajos de descubrimiento/refresco (`jobs`)."""

    id: str = Field(default_factory=new_id)
    job_type: JobType
    payload: dict[str, Any] = Field(default_factory=dict)
    priority: int = 5
    status: JobStatus = "queued"
    attempts: int = 0
    error: str | None = None
    created_at: str = Field(default_factory=utc_now_iso)
    finished_at: str | None = None


class PlaceBenchmark(BaseModel):
    """Métricas agregadas de perfil + reseñas (24 meses) para un local."""

    place: PlaceProfile
    distance_meters: float | None = None
    reviews_in_window: int = Field(default=0, ge=0)
    owner_response_rate: float = Field(default=0.0, ge=0.0, le=100.0)
    avg_owner_response_days: float | None = None
    reviews_per_month: float = Field(default=0.0, ge=0.0)
    suspicious_burst_count: int = Field(default=0, ge=0)
    suspicious_burst_alert: str | None = None


class CompetitorGroupSummary(BaseModel):
    """Resumen comparativo del grupo de competidores locales para el agente de IA."""

    pyme_type: str
    city: str
    total_competitors: int = Field(ge=0)
    total_reviews_in_window: int = Field(ge=0)
    avg_rating: float = Field(default=0.0, ge=0.0, le=5.0)
    avg_photos_count: float = Field(default=0.0, ge=0.0)
    avg_reviews_count: float = Field(default=0.0, ge=0.0)
    avg_owner_response_rate: float = Field(default=0.0, ge=0.0, le=100.0)
    pct_with_website: float = Field(default=0.0, ge=0.0, le=100.0)
    pct_with_opening_hours: float = Field(default=0.0, ge=0.0, le=100.0)
    profile_gap_highlights: list[str] = Field(default_factory=list)
    suspicious_places: list[str] = Field(default_factory=list)


class GmapsCacheStats(BaseModel):
    places_cache_hit: int = 0
    places_synced: int = 0
    places_delta_skipped: int = 0
    places_cooldown_skipped: int = 0
    reviews_upserted: int = 0
    reviews_pruned_old: int = 0


class GmapsAnalyzeRequest(BaseModel):
    pyme_type: str = Field(min_length=1, max_length=120, description="Rubro (ej. veterinaria)")
    city: str = Field(min_length=1, max_length=120, description="Ciudad (ej. Valparaíso, Chile)")
    client_name: str | None = Field(
        default=None,
        max_length=200,
        description="Nombre opcional de la pyme cliente para comparar su perfil con la competencia",
    )
    client_place_id: str | None = Field(
        default=None,
        description="place_id opcional de la pyme cliente en Google Maps",
    )
    client_maps_url: str | None = Field(
        default=None,
        max_length=2000,
        description="Link de Google Maps de la pyme cliente (también maps.app.goo.gl)",
    )
    client_location: str | None = Field(
        default=None,
        max_length=200,
        description="Dirección o barrio de la pyme cliente, para afinar la búsqueda por nombre",
    )
    client_choice: str | None = Field(
        default=None,
        max_length=200,
        description="Respuesta del cliente a las opciones mostradas ('2', 'la de Reñaca', ...)",
    )
    max_competitors: int = Field(default=5, ge=1, le=20)
    max_reviews_per_place: int = Field(default=50, ge=1, le=300)
    force_refresh: bool = False


class GmapsClientMatchResult(BaseModel):
    """Respuesta cuando la pyme cliente no quedó confirmada: no se genera informe."""

    status: Literal["ambiguous", "not_found"]
    message: str
    candidates: list[MatchCandidate] = Field(default_factory=list)


class GmapsAnalyzeResponse(BaseModel):
    status: Literal["ok"] = "ok"
    match: ClientMatch | None = None
    client: Client | None = None
    client_benchmark: PlaceBenchmark | None = None
    summary: CompetitorGroupSummary
    competitors: list[PlaceBenchmark]
    reviews: list[Review]
    cache_stats: GmapsCacheStats


class GmapsManualRefreshRequest(BaseModel):
    client_id: str | None = None
    place_ids: list[str] = Field(default_factory=list)
    max_reviews_per_place: int = Field(default=50, ge=1, le=300)


class GmapsManualRefreshResponse(BaseModel):
    job_id: str
    refreshed_place_ids: list[str]
    cooldown_skipped_place_ids: list[str]
    delta_skipped_place_ids: list[str]
    reviews_upserted: int
