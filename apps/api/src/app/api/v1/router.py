from fastapi import APIRouter

from app.agents.tools.routes import router as tools_router
from app.channels.whatsapp.routes import router as whatsapp_router
from app.modules.geo.routes import router as geo_router
from app.modules.gmaps.routes import router as gmaps_router
from app.modules.instagram.routes import router as instagram_router

api_router = APIRouter()
api_router.include_router(gmaps_router, prefix="/gmaps", tags=["gmaps"])
api_router.include_router(geo_router, prefix="/geo", tags=["geo"])
api_router.include_router(instagram_router, prefix="/instagram", tags=["instagram"])
api_router.include_router(tools_router, prefix="/tools", tags=["agent-tools"])
api_router.include_router(whatsapp_router, prefix="/whatsapp", tags=["whatsapp"])
