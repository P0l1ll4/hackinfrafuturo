"""WhatsApp Cloud API de Meta: envío, firma del webhook y lectura de mensajes entrantes."""

import hashlib
import hmac
from dataclasses import dataclass
from typing import Any, Protocol

import httpx

# La Cloud API admite hasta 4.096 caracteres por mensaje de texto.
MAX_CHARS = 4000


class Sender(Protocol):
    async def send(self, to: str, body: str) -> None: ...


def split_message(text: str, limit: int = MAX_CHARS) -> list[str]:
    """Parte un texto largo por párrafos/líneas sin pasar el límite de WhatsApp."""
    text = text.strip()
    parts: list[str] = []
    while len(text) > limit:
        cut = text.rfind("\n\n", 0, limit)
        if cut <= 0:
            cut = text.rfind("\n", 0, limit)
        if cut <= 0:
            cut = text.rfind(" ", 0, limit)
        if cut <= 0:
            cut = limit
        parts.append(text[:cut].rstrip())
        text = text[cut:].lstrip()
    if text:
        parts.append(text)
    return parts


class MetaSender:
    def __init__(self, token: str, phone_number_id: str, version: str = "v23.0") -> None:
        self._url = f"https://graph.facebook.com/{version}/{phone_number_id}/messages"
        self._headers = {"Authorization": f"Bearer {token}"}

    async def send(self, to: str, body: str) -> None:
        async with httpx.AsyncClient(timeout=20) as client:
            for part in split_message(body, MAX_CHARS):
                response = await client.post(
                    self._url,
                    headers=self._headers,
                    json={
                        "messaging_product": "whatsapp",
                        "to": to,
                        "type": "text",
                        "text": {"body": part, "preview_url": False},
                    },
                )
                if response.status_code >= 400:
                    raise RuntimeError(
                        f"Meta respondió {response.status_code}: {response.text[:300]}"
                    )


def is_valid_signature(app_secret: str, body: bytes, header: str) -> bool:
    """Cabecera X-Hub-Signature-256 = 'sha256=' + HMAC-SHA256(app_secret, cuerpo crudo)."""
    expected = "sha256=" + hmac.new(app_secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header or "")


@dataclass
class Incoming:
    id: str
    phone: str  # wa_id del cliente, ej. "56912345678"
    text: str


def parse_messages(payload: dict[str, Any]) -> list[Incoming]:
    """Extrae los mensajes del cliente; ignora avisos de estado (enviado, leído…)."""
    found = []
    for entry in payload.get("entry", []):
        for change in entry.get("changes", []):
            for message in change.get("value", {}).get("messages", []):
                kind = message.get("type")
                if kind == "text":
                    text = message.get("text", {}).get("body", "")
                elif kind == "button":
                    text = message.get("button", {}).get("text", "")
                elif kind == "interactive":
                    reply = message.get("interactive", {})
                    text = (reply.get("button_reply") or reply.get("list_reply") or {}).get(
                        "title", ""
                    )
                else:  # audio, imagen, sticker…: el agente pedirá texto
                    text = f"(el cliente envió un mensaje de tipo {kind}, no texto)"
                found.append(
                    Incoming(id=message.get("id", ""), phone=message.get("from", ""), text=text)
                )
    return found
