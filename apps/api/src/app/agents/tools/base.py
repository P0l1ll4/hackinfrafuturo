"""Contrato base estandarizado para todos los tools consumidos por el agente de IA."""

from __future__ import annotations

import logging
import time
from abc import ABC, abstractmethod
from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel, ValidationError

from app.core.logging import log_event

logger = logging.getLogger("app.agents.tools")


class ToolDefinition(BaseModel):
    """Metadatos y esquema JSON de entrada de un tool."""

    name: str
    description: str
    parameters: dict[str, Any]


class ToolResult(BaseModel):
    """Sobre estándar que todo tool retorna al agente de IA (nunca lanza excepciones crudas)."""

    ok: bool
    tool_name: str
    data: dict[str, Any] | None = None
    error: str | None = None
    duration_ms: float


class AgentTool[InputT: BaseModel](ABC):
    """Clase base para estandarizar herramientas de dominio (GEO, Instagram, etc.)."""

    name: str
    description: str
    args_schema: type[InputT]

    def definition(self) -> ToolDefinition:
        return ToolDefinition(
            name=self.name,
            description=self.description,
            parameters=self.args_schema.model_json_schema(),
        )

    def to_openai_tool(self) -> dict[str, Any]:
        """Exporta el tool en formato function-calling compatible con OpenAI / Velum."""
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.args_schema.model_json_schema(),
            },
        }

    @abstractmethod
    async def execute(self, args: InputT) -> dict[str, Any]:
        """Lógica del tool con argumentos ya validados por Pydantic."""

    async def invoke(self, arguments: Mapping[str, Any] | InputT) -> ToolResult:
        """Valida argumentos, ejecuta el tool, mide latencia y registra logs estructurados."""
        started = time.monotonic()

        try:
            validated = (
                arguments
                if isinstance(arguments, self.args_schema)
                else self.args_schema.model_validate(dict(arguments))
            )
        except ValidationError as exc:
            duration_ms = round((time.monotonic() - started) * 1000, 2)
            log_event(
                logger,
                logging.WARNING,
                "agent_tool_validation_failed",
                f"Argumentos inválidos para el tool '{self.name}': {exc}",
                tool_name=self.name,
                duration_ms=duration_ms,
            )
            return ToolResult(
                ok=False,
                tool_name=self.name,
                error=f"Argumentos inválidos: {exc}",
                duration_ms=duration_ms,
            )

        log_event(
            logger,
            logging.INFO,
            "agent_tool_started",
            f"Ejecutando tool '{self.name}'",
            tool_name=self.name,
            arguments=validated.model_dump(mode="json"),
        )

        try:
            data = await self.execute(validated)
        except Exception as exc:
            duration_ms = round((time.monotonic() - started) * 1000, 2)
            log_event(
                logger,
                logging.ERROR,
                "agent_tool_failed",
                f"El tool '{self.name}' falló: {exc}",
                exc_info=True,
                tool_name=self.name,
                duration_ms=duration_ms,
            )
            return ToolResult(
                ok=False,
                tool_name=self.name,
                error=f"{type(exc).__name__}: {exc}",
                duration_ms=duration_ms,
            )

        duration_ms = round((time.monotonic() - started) * 1000, 2)
        log_event(
            logger,
            logging.INFO,
            "agent_tool_completed",
            f"Tool '{self.name}' completado correctamente",
            tool_name=self.name,
            duration_ms=duration_ms,
        )
        return ToolResult(
            ok=True,
            tool_name=self.name,
            data=data,
            duration_ms=duration_ms,
        )
