"""Configuración leída de variables de entorno / .env."""

from functools import lru_cache
from pathlib import Path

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
    geo_data_dir: Path = Path("data")
    geo_concurrency: int = 3
    geo_max_queries_per_round: int = 40  # protege la cuota gratis (Tavily: 1.000/mes)
    geo_max_sources: int = 8  # fuentes más citadas que se leen y analizan por ronda


@lru_cache
def get_settings() -> Settings:
    return Settings()
