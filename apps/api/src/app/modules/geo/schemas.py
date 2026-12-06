"""Modelos de cada colección (JSON normalizados) y de entrada/salida de la API."""

import uuid
from datetime import UTC, datetime
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, Field


def new_id() -> str:
    return str(uuid.uuid4())


def now() -> datetime:
    return datetime.now(UTC)


# ---------- Colecciones ----------


Sentiment = Literal["positive", "neutral", "negative"]


class Brand(BaseModel):
    id: str = Field(default_factory=new_id)
    name: str
    aliases: list[str] = []
    competitors: list[str] = []
    website: str | None = None  # para la auditoría y para saber si las IA citan tu web
    created_at: datetime = Field(default_factory=now)


class Prompt(BaseModel):
    id: str = Field(default_factory=new_id)
    brand_id: str
    text: str
    created_at: datetime = Field(default_factory=now)


class RoundStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    ANALYZING = "analyzing"  # preguntas terminadas; analizando brechas y recomendaciones
    COMPLETED = "completed"
    FAILED = "failed"


class Round(BaseModel):
    id: str = Field(default_factory=new_id)
    brand_id: str
    status: RoundStatus = RoundStatus.QUEUED
    repetitions: int
    engines: list[str]  # motores consultados: velum_search, gemini
    planned_queries: int = 0  # preguntas × motores × repeticiones
    completed_queries: int = 0  # progreso
    error: str | None = None
    created_at: datetime = Field(default_factory=now)
    finished_at: datetime | None = None


class Citation(BaseModel):
    """Fuente que la IA usó para responder (solo en motores con búsqueda web)."""

    url: str
    title: str | None = None
    domain: str | None = None


class EngineResponse(BaseModel):
    id: str = Field(default_factory=new_id)
    round_id: str
    prompt_id: str
    engine: str
    attempt: int
    text: str | None = None
    citations: list[Citation] = []
    error: str | None = None
    created_at: datetime = Field(default_factory=now)


class Mention(BaseModel):
    id: str = Field(default_factory=new_id)
    response_id: str
    brand: str
    is_own: bool
    position: int  # 1 = primera marca mencionada en la respuesta
    sentiment: Sentiment | None = None  # tono con que la IA habla de la marca
    sentiment_reason: str | None = None
    discovered: bool = False  # True si no estaba en la lista de competidores (lo detectó la IA)


class Gap(BaseModel):
    """Por qué la IA prefirió a otras marcas en una pregunta."""

    prompt_id: str
    winners: list[str] = []
    valued_attributes: list[str] = []
    why_not_us: str
    key_sources: list[str] = []  # dominios citados que más influyen en la respuesta


class Insight(BaseModel):
    """Diagnóstico de una ronda (análisis de brechas). Puede haber varios si se relanza."""

    id: str = Field(default_factory=new_id)
    round_id: str
    overall: str | None = None
    gaps: list[Gap] = []
    error: str | None = None
    created_at: datetime = Field(default_factory=now)


class Recommendation(BaseModel):
    id: str = Field(default_factory=new_id)
    round_id: str
    insight_id: str
    title: str
    description: str
    type: Literal["contenido", "presencia", "producto", "tecnico"]
    priority: Literal["alta", "media", "baja"]
    prompt_ids: list[str] = []
    draft: str | None = None  # borrador de contenido listo para usar


SiteType = Literal[
    "directorio", "medio", "resenas", "blog", "web_marca", "marketplace", "foro_redes", "otro"
]


class Source(BaseModel):
    """Página citada por las IA en una ronda, leída y analizada."""

    id: str = Field(default_factory=new_id)
    round_id: str
    url: str
    final_url: str | None = None  # tras seguir redirecciones (p. ej. las de Gemini)
    domain: str | None = None
    title: str | None = None
    times_cited: int  # nº de respuestas que la citan
    fetched: bool = False
    error: str | None = None
    mentions_brand: bool = False
    brands_mentioned: list[str] = []
    site_type: SiteType | None = None
    summary: str | None = None
    opportunity: str | None = None  # qué podría hacer la marca con este sitio
    created_at: datetime = Field(default_factory=now)


class AuditCheck(BaseModel):
    key: str
    label: str
    status: Literal["ok", "warn", "fail"]
    detail: str


class Audit(BaseModel):
    """Auditoría técnica GEO de la web de la marca (sin IA)."""

    id: str = Field(default_factory=new_id)
    brand_id: str
    url: str
    score: int  # 0-100
    checks: list[AuditCheck]
    created_at: datetime = Field(default_factory=now)


# ---------- Entrada ----------


class BrandCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    aliases: list[str] = Field(default=[], description="Otras formas de escribir la marca")
    competitors: list[str] = []
    website: str | None = Field(default=None, description="Ej.: https://mimarca.cl")


class BrandUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    aliases: list[str] | None = None
    competitors: list[str] | None = None
    website: str | None = None


class PromptCreate(BaseModel):
    text: str = Field(min_length=3, max_length=1000)


# ---------- Salida ----------


class ResponseDetail(EngineResponse):
    mentions: list[Mention] = []


class RoundDetail(Round):
    responses: list[ResponseDetail] = []


class PromptSummary(BaseModel):
    prompt_id: str
    text: str
    responses: int
    appearances: int
    appearance_rate: float


class EngineSummary(BaseModel):
    engine: str
    responses: int
    failed_responses: int
    appearances: int
    appearance_rate: float
    avg_position: float | None


class RoundSummary(BaseModel):
    round_id: str
    brand: str
    status: RoundStatus
    total_responses: int
    failed_responses: int
    appearances: int
    appearance_rate: float = Field(description="% de respuestas válidas donde aparece la marca")
    avg_position: float | None = Field(description="Posición media cuando aparece (1 = primera)")
    share_of_voice: dict[str, float] = Field(
        description="% de las menciones totales que se lleva cada marca"
    )
    competitor_appearances: dict[str, int]
    own_sentiment: dict[str, int] = Field(
        description="Cuántas veces la IA habló de la marca en tono positivo/neutral/negativo"
    )
    by_engine: list[EngineSummary]
    by_prompt: list[PromptSummary]
    discovered_competitors: dict[str, int] = Field(
        description="Marcas que la IA nombró y no estaban en tu lista (nº de respuestas)"
    )
    top_domains: dict[str, int] = Field(
        description="Dominios más citados por las IA con búsqueda web (nº de respuestas)"
    )
    own_site_citations: int = Field(description="Respuestas que citan tu propia web")


class InsightDetail(Insight):
    recommendations: list[Recommendation] = []


class EngineInfo(BaseModel):
    name: str
    description: str


class HistoryPoint(BaseModel):
    round_id: str
    created_at: datetime
    status: RoundStatus
    appearance_rate: float
    avg_position: float | None
    share_of_voice: float = Field(description="% de las menciones que se lleva tu marca")
    by_engine: dict[str, float]
