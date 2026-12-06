from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.v1.router import api_router
from app.core.config import get_settings
from app.core.logging import configure_logging
from app.modules.geo.service import fail_interrupted_rounds
from app.modules.geo.store import get_store
from app.modules.gmaps.service import fail_interrupted_gmaps_jobs
from app.modules.gmaps.storage import get_gmaps_storage
from app.modules.instagram.service import fail_interrupted_scrapes
from app.modules.instagram.storage import get_instagram_storage


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    configure_logging(settings.logs_dir, level=settings.log_level)
    # Si el servidor se reinició con tareas en segundo plano a medias, se marcan como fallidas.
    await fail_interrupted_rounds(get_store())
    await fail_interrupted_scrapes(get_instagram_storage())
    await fail_interrupted_gmaps_jobs(get_gmaps_storage())
    yield


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(title=settings.app_name, version="0.1.0", lifespan=lifespan)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.include_router(api_router, prefix="/api/v1")

    @app.get("/health", tags=["health"])
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    return app


app = create_app()
