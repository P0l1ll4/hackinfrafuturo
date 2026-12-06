"""Registro central de Agent Tools para descubrimiento e invocación unificada."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from app.agents.tools.base import AgentTool, ToolDefinition, ToolResult
from app.agents.tools.geo_tool import GeoAnalysisTool, GeoWebsiteAuditTool
from app.agents.tools.instagram_tool import InstagramCompetitorsTool


class ToolRegistry:
    """Contenedor estándar de tools disponibles para el agente de IA."""

    def __init__(self) -> None:
        self._tools: dict[str, AgentTool[Any]] = {}

    def register(self, tool: AgentTool[Any]) -> None:
        if tool.name in self._tools:
            raise ValueError(f"El tool '{tool.name}' ya está registrado.")
        self._tools[tool.name] = tool

    def get(self, name: str) -> AgentTool[Any]:
        tool = self._tools.get(name)
        if tool is None:
            raise KeyError(
                f"Tool '{name}' no registrado. Disponibles: {sorted(self._tools.keys())}"
            )
        return tool

    def list_tools(self) -> list[AgentTool[Any]]:
        return list(self._tools.values())

    def list_definitions(self) -> list[ToolDefinition]:
        return [tool.definition() for tool in self._tools.values()]

    def to_openai_tools(self) -> list[dict[str, Any]]:
        """Retorna todas las herramientas en formato function-calling (OpenAI / Velum)."""
        return [tool.to_openai_tool() for tool in self._tools.values()]

    async def invoke(self, name: str, arguments: Mapping[str, Any]) -> ToolResult:
        tool = self.get(name)
        return await tool.invoke(arguments)


def build_default_registry(
    *,
    instagram_tool: InstagramCompetitorsTool | None = None,
    geo_analysis_tool: GeoAnalysisTool | None = None,
    geo_audit_tool: GeoWebsiteAuditTool | None = None,
) -> ToolRegistry:
    """Construye el registro estándar con todos los tools del proyecto (GEO + Instagram)."""
    registry = ToolRegistry()
    registry.register(instagram_tool or InstagramCompetitorsTool())
    registry.register(geo_analysis_tool or GeoAnalysisTool())
    registry.register(geo_audit_tool or GeoWebsiteAuditTool())
    return registry


def get_tool_registry() -> ToolRegistry:
    return build_default_registry()
