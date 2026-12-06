"""Simulador del bot de WhatsApp en la terminal (mismo agente, tools reales, IA real).

Sirve para probar el flujo completo sin Meta: lo que escribes llega al agente como si fuera
un mensaje de WhatsApp y las respuestas (incluido el diagnóstico) se imprimen aquí.
Ojo: las tools son reales y gastan créditos de Apify / Tavily / Velum.

Uso (desde apps/api):
    uv run python scripts/whatsapp_console.py            # número de prueba por defecto
    uv run python scripts/whatsapp_console.py 56900000001
Escribe "reiniciar" para empezar de cero y "salir" para terminar.
"""

import asyncio
import sys

from app.agents.tools.registry import build_default_registry
from app.channels.whatsapp.bot import WhatsAppAgent
from app.channels.whatsapp.llm import VelumChat
from app.channels.whatsapp.sessions import SessionStore
from app.core.config import get_settings
from app.core.logging import configure_logging


class ConsoleSender:
    async def send(self, to: str, body: str) -> None:
        print(f"\n🤖 {body}\n")


async def main(phone: str) -> None:
    settings = get_settings()
    if not settings.inkling_api_key:
        sys.exit("Falta INKLING_API_KEY en apps/api/.env")
    configure_logging(settings.logs_dir, emit_stderr=False)  # logs a archivo, no a la consola

    agent = WhatsAppAgent(
        SessionStore(settings.whatsapp_data_dir / "console"),
        build_default_registry(),
        VelumChat(settings.inkling_api_key, settings.inkling_base_url, settings.inkling_model),
    )
    sender = ConsoleSender()
    print(f"Simulador de WhatsApp ({phone}). 'salir' para terminar.\n")

    while True:
        try:
            text = await asyncio.to_thread(input, "🧑 ")
        except EOFError:
            break
        if text.strip().lower() in {"salir", "exit", "quit"}:
            break
        reply = await agent.handle(phone, text)
        for message in reply.messages:
            await sender.send(phone, message)
        if reply.job:
            print(f"   (ejecutando {reply.job.name}… puede tardar varios minutos)")
            await agent.run_job(phone, reply.job, sender)


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else "56900000000"))
