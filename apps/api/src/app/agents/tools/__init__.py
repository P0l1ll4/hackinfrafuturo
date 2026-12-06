"""Catálogo público de Agent Tools estandarizados (Google Maps + Instagram + GEO)."""

from app.agents.tools.base import AgentTool, ToolDefinition, ToolResult
from app.agents.tools.geo_tool import (
    GeoAnalysisInput,
    GeoAnalysisTool,
    GeoWebsiteAuditInput,
    GeoWebsiteAuditTool,
)
from app.agents.tools.gmaps_tool import GmapsCompetitorsInput, GmapsCompetitorsTool
from app.agents.tools.instagram_tool import (
    InstagramCompetitorsTool,
    InstagramTopCompetitorsInput,
)
from app.agents.tools.registry import ToolRegistry, build_default_registry, get_tool_registry

__all__ = [
    "AgentTool",
    "GeoAnalysisInput",
    "GeoAnalysisTool",
    "GeoWebsiteAuditInput",
    "GeoWebsiteAuditTool",
    "GmapsCompetitorsInput",
    "GmapsCompetitorsTool",
    "InstagramCompetitorsTool",
    "InstagramTopCompetitorsInput",
    "ToolDefinition",
    "ToolRegistry",
    "ToolResult",
    "build_default_registry",
    "get_tool_registry",
]
