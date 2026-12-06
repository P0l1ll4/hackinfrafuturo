"""Estado de cada número de WhatsApp (datos del negocio + historial) en `sessions.json`."""

import asyncio
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from app.core.config import get_settings
from app.modules.geo.store import _read_json, _write_json_atomic

# Si el servidor se reinicia con una tarea a medias, el número se libera pasado este tiempo.
BUSY_TIMEOUT = timedelta(minutes=20)
MAX_HISTORY = 40  # mensajes guardados por número


def now() -> datetime:
    return datetime.now(UTC)


class Session(BaseModel):
    phone: str
    business: str | None = None
    category: str | None = None  # rubro, como lo buscaría un cliente
    city: str | None = None
    website: str | None = None
    last_diagnosis: str | None = None  # datos clave del último diagnóstico (para publicaciones)
    post_draft: str | None = None  # último texto de publicación propuesto
    history: list[dict[str, Any]] = []  # mensajes en formato OpenAI (user/assistant/tool)
    busy_action: str | None = None  # tool en curso (una a la vez por número)
    busy_since: datetime | None = None
    updated_at: datetime | None = None

    def is_busy(self) -> bool:
        return bool(self.busy_action and self.busy_since and now() - self.busy_since < BUSY_TIMEOUT)

    def add(self, *messages: dict[str, Any]) -> None:
        self.history.extend(messages)
        if len(self.history) > MAX_HISTORY:
            self.history = trim_history(self.history, MAX_HISTORY)


def trim_history(history: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    """Recorta empezando en un mensaje del usuario: nunca deja un resultado de tool huérfano."""
    tail = history[-limit:]
    for i, message in enumerate(tail):
        if message.get("role") == "user":
            return tail[i:]
    return []


class SessionStore:
    def __init__(self, data_dir: Path) -> None:
        self.path = data_dir / "sessions.json"
        self._file_lock = asyncio.Lock()
        self._phone_locks: dict[str, asyncio.Lock] = {}

    def lock(self, phone: str) -> asyncio.Lock:
        """Serializa lo que se hace con un mismo número (mensajes seguidos, fin de tareas)."""
        return self._phone_locks.setdefault(phone, asyncio.Lock())

    async def get(self, phone: str) -> Session:
        data = await asyncio.to_thread(_read_json, self.path)
        record = data.get(phone)
        return Session.model_validate(record) if record else Session(phone=phone)

    async def save(self, session: Session) -> Session:
        session.updated_at = now()
        async with self._file_lock:
            data = await asyncio.to_thread(_read_json, self.path)
            data[session.phone] = session.model_dump(mode="json")
            await asyncio.to_thread(_write_json_atomic, self.path, data)
        return session


@lru_cache
def get_session_store() -> SessionStore:
    return SessionStore(get_settings().whatsapp_data_dir)
