"""Configuración centralizada leída de variables de entorno / `.env`."""

from functools import lru_cache
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_name: str = "HackInfraFuturo API"
    cors_origins: list[str] = ["http://localhost:3000"]

    # Velum Labs (API compatible con OpenAI)
    inkling_api_key: str | None = None
    inkling_base_url: str = "https://inkling.velum.sh/v1"
    inkling_model: str = "inkling-2-mini"

    # Gemini con búsqueda de Google. En cuentas nuevas la búsqueda exige facturación activada,
    # por eso el motor solo se activa con gemini_search=True.
    gemini_api_key: str | None = None
    gemini_model: str = "gemini-3.5-flash-lite"
    gemini_search: bool = False

    # Tavily (buscador para el motor velum_search)
    tavily_api_key: str | None = None

    # GEO
    geo_data_dir: Path = Path("data/geo")
    geo_concurrency: int = 3
    geo_max_queries_per_round: int = 40  # protege la cuota gratis (Tavily: 1.000/mes)
    geo_max_sources: int = 8  # fuentes más citadas que se leen y analizan por ronda

    # Instagram (Scraping automático Top 3 + Cache-Aside 30 días)
    apify_api_token: str | None = None
    instagram_data_dir: Path = Path("data/instagram")
    instagram_cache_ttl_days: int = Field(default=30, ge=1)
    instagram_top_competitors: int = Field(default=3, ge=1, le=3)
    instagram_discovery_search_limit: int = Field(default=15, ge=3)
    instagram_discovery_min_profiles: int = Field(default=1, ge=1)
    instagram_discovery_cutoff_seconds: float = Field(default=30.0, gt=0)
    instagram_max_posts_per_profile: int = Field(default=10, ge=1)

    # Google Maps (Perfiles + Reseñas 24 meses + TTL 7 días por local)
    gmaps_data_dir: Path = Path("data/gmaps")
    gmaps_place_ttl_days: int = Field(default=7, ge=1)
    gmaps_manual_refresh_cooldown_hours: int = Field(default=24, ge=1)
    gmaps_review_window_months: int = Field(default=24, ge=1)
    gmaps_default_max_competitors: int = Field(default=5, ge=1, le=20)
    gmaps_max_reviews_per_place: int = Field(default=50, ge=1, le=500)
    gmaps_delta_known_streak_cutoff: int = Field(default=5, ge=1)
    # Emparejamiento del nombre que da el cliente con su ficha de Maps (puntaje 0-100)
    gmaps_match_high: float = Field(default=90.0, ge=0.0, le=100.0)
    gmaps_match_min_margin: float = Field(default=10.0, ge=0.0, le=100.0)
    gmaps_match_low: float = Field(default=60.0, ge=0.0, le=100.0)

    # WhatsApp (canal conversacional que invoca los Agent Tools)
    whatsapp_data_dir: Path = Path("data/whatsapp")
    whatsapp_geo_repetitions: int = Field(default=2, ge=1, le=5)

    # WhatsApp Cloud API de Meta
    meta_wa_token: str | None = None  # token de acceso (temporal 24 h o de usuario del sistema)
    meta_wa_phone_number_id: str | None = None
    meta_wa_verify_token: str | None = None  # el mismo que se escribe al configurar el webhook
    meta_app_secret: str | None = None  # si está, se valida la firma X-Hub-Signature-256
    meta_graph_version: str = "v25.0"

    # Logs estructurados (JSONL)
    logs_dir: Path = Path("data/logs")
    log_level: str = "INFO"


@lru_cache
def get_settings() -> Settings:
    return Settings()
