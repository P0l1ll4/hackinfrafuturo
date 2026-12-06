"""Endpoints de inspección e invocación del catálogo de Agent Tools (`/api/v1/tools`)."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, status

from app.agents.tools.base import ToolDefinition, ToolResult
from app.agents.tools.registry import ToolRegistry, get_tool_registry

router = APIRouter()

RegistryDep = Annotated[ToolRegistry, Depends(get_tool_registry)]


@router.get("", response_model=list[ToolDefinition])
async def list_tools(registry: RegistryDep) -> list[ToolDefinition]:
    """Lista los tools estandarizados disponibles para el agente de IA (GEO + Instagram)."""
    return registry.list_definitions()


@router.get("/openai")
async def list_openai_tools(registry: RegistryDep) -> list[dict[str, Any]]:
    """Exporta los tools en formato function-calling compatible con OpenAI / Velum."""
    return registry.to_openai_tools()


@router.post("/{tool_name}/invoke", response_model=ToolResult)
async def invoke_tool(
    tool_name: str,
    arguments: dict[str, Any],
    registry: RegistryDep,
) -> ToolResult:
    """Ejecuta un tool registrado por nombre con argumentos validados."""
    try:
        return await registry.invoke(tool_name, arguments)
    except KeyError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
