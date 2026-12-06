"""Webhook de WhatsApp Cloud API de Meta (`/api/v1/whatsapp/meta/webhook`).

Meta corta a los pocos segundos y el agente (LLM + tools) puede tardar más: se responde al
tiro y todo se procesa en segundo plano, enviando los mensajes por la Graph API.
"""

import logging
from typing import Annotated

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    HTTPException,
    Query,
    Request,
    status,
)
from fastapi.responses import PlainTextResponse

from app.agents.tools.registry import ToolRegistry, get_tool_registry
from app.channels.whatsapp import meta_client
from app.channels.whatsapp.bot import WhatsAppAgent, send_all
from app.channels.whatsapp.llm import ChatModel, VelumChat
from app.channels.whatsapp.meta_client import Sender
from app.channels.whatsapp.sessions import get_session_store
from app.core.config import Settings, get_settings

logger = logging.getLogger(__name__)

router = APIRouter()


def get_chat_model(settings: Annotated[Settings, Depends(get_settings)]) -> ChatModel:
    if not settings.inkling_api_key:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "Falta INKLING_API_KEY en apps/api/.env"
        )
    return VelumChat(settings.inkling_api_key, settings.inkling_base_url, settings.inkling_model)


def get_agent(
    registry: Annotated[ToolRegistry, Depends(get_tool_registry)],
    model: Annotated[ChatModel, Depends(get_chat_model)],
) -> WhatsAppAgent:
    return WhatsAppAgent(get_session_store(), registry, model)


async def process_message(agent: WhatsAppAgent, sender: Sender, phone: str, text: str) -> None:
    reply = await agent.handle(phone, text)
    await send_all(sender, phone, reply.messages)
    if reply.job:
        await agent.run_job(phone, reply.job, sender)


_seen_ids: dict[str, None] = {}  # Meta reintenta si no respondemos rápido: se ignoran duplicados


def get_meta_sender(settings: Annotated[Settings, Depends(get_settings)]) -> Sender:
    if not (settings.meta_wa_token and settings.meta_wa_phone_number_id):
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "Faltan META_WA_TOKEN y META_WA_PHONE_NUMBER_ID en apps/api/.env",
        )
    return meta_client.MetaSender(
        settings.meta_wa_token, settings.meta_wa_phone_number_id, settings.meta_graph_version
    )


@router.get("/meta/webhook", response_class=PlainTextResponse)
async def meta_verify(
    settings: Annotated[Settings, Depends(get_settings)],
    mode: Annotated[str, Query(alias="hub.mode")] = "",
    token: Annotated[str, Query(alias="hub.verify_token")] = "",
    challenge: Annotated[str, Query(alias="hub.challenge")] = "",
) -> str:
    """Meta llama a este GET al guardar el webhook: hay que devolver el challenge."""
    if (
        mode == "subscribe"
        and settings.meta_wa_verify_token
        and token == settings.meta_wa_verify_token
    ):
        return challenge
    raise HTTPException(status.HTTP_403_FORBIDDEN, "Token de verificación inválido")


@router.post("/meta/webhook")
async def meta_webhook(
    request: Request,
    background: BackgroundTasks,
    settings: Annotated[Settings, Depends(get_settings)],
    agent: Annotated[WhatsAppAgent, Depends(get_agent)],
    sender: Annotated[Sender, Depends(get_meta_sender)],
) -> dict[str, str]:
    body = await request.body()
    if settings.meta_app_secret and not meta_client.is_valid_signature(
        settings.meta_app_secret, body, request.headers.get("X-Hub-Signature-256", "")
    ):
        logger.warning("Webhook de Meta con firma inválida")
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Firma de Meta inválida")

    for message in meta_client.parse_messages(await request.json()):
        if not message.phone or message.id in _seen_ids:
            continue
        _seen_ids[message.id] = None
        if len(_seen_ids) > 1000:
            _seen_ids.pop(next(iter(_seen_ids)))
        background.add_task(process_message, agent, sender, message.phone, message.text)
    return {"status": "ok"}
