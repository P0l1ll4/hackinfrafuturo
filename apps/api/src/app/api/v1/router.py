from fastapi import APIRouter

from app.modules.geo.routes import router as geo_router

api_router = APIRouter()
api_router.include_router(geo_router, prefix="/geo", tags=["geo"])
