"""Pruebas del canal WhatsApp (agente + Cloud API de Meta) con un modelo falso que sigue un guion."""

from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.channels.whatsapp.actions import (
    PIPELINE,
    TOOL_CONFIGS,
    format_audit,
    format_gmaps,
    format_instagram,
    geo_prompts,
)
from app.channels.whatsapp.bot import BUSY, DIAGNOSIS_WORKING, FAILED, Job, Step, WhatsAppAgent
from app.channels.whatsapp.llm import ChatReply, ToolCall, _strip_think
from app.channels.whatsapp.meta_client import is_valid_signature, split_message
from app.channels.whatsapp.routes import get_agent
from app.channels.whatsapp.sessions import Session, SessionStore, trim_history
from app.core.config import Settings, get_settings
from app.main import app
from tests.test_agent_tools import _build_test_registry, stub_geo_network  # noqa: F401

PHONE = "56911112222"

PROFILE = {
    "business": "Zapatillas Ñandú",
    "category": "zapatillas para correr",
    "city": "Santiago",
    "website": "nandu.cl",
}
# Coincide con los locales falsos de Google Maps de `test_agent_tools`.
VET_PROFILE = {
    "business": "Clínica Veterinaria Cerro Alegre",
    "category": "veterinaria",
    "city": "Valparaíso, Chile",
    "website": "nandu.cl",
}


def say(text: str) -> ChatReply:
    return ChatReply(content=text)


def call(name: str, **arguments: Any) -> ChatReply:
    return ChatReply(tool_calls=[ToolCall(id=f"call_{name}", name=name, arguments=arguments)])


class ScriptedModel:
    """Devuelve las respuestas del guion en orden y guarda lo que recibió."""

    def __init__(self, *script: ChatReply) -> None:
        self.script = list(script)
        self.calls: list[tuple[list[dict[str, Any]], list[dict[str, Any]] | None]] = []

    async def chat(self, messages, tools=None) -> ChatReply:
        self.calls.append((messages, tools))
        return self.script.pop(0) if self.script else say("ok")


class FakeSender:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    async def send(self, to: str, body: str) -> None:
        self.sent.append((to, body))


def make_agent(tmp_path: Path, model: ScriptedModel) -> WhatsAppAgent:
    return WhatsAppAgent(SessionStore(tmp_path / "wa"), _build_test_registry(tmp_path), model)


# ---------- utilidades ----------


def test_split_message_respects_limit() -> None:
    text = "\n\n".join(["párrafo " * 30] * 20)
    parts = split_message(text, limit=500)
    assert len(parts) > 1 and all(len(p) <= 500 for p in parts)
    assert split_message("corto") == ["corto"]


def test_meta_signature_validation() -> None:
    import hashlib
    import hmac

    body = b'{"entry": []}'
    header = "sha256=" + hmac.new(b"secreto", body, hashlib.sha256).hexdigest()
    assert is_valid_signature("secreto", body, header)
    assert not is_valid_signature("secreto", body + b" ", header)
    assert not is_valid_signature("secreto", body, "")


def test_trim_history_never_starts_with_tool_result() -> None:
    history = [
        {"role": "user", "content": "a"},
        {"role": "assistant", "tool_calls": []},
        {"role": "tool", "content": "x"},
        {"role": "user", "content": "b"},
        {"role": "assistant", "content": "c"},
    ]
    assert trim_history(history, 3) == history[3:]
    assert _strip_think("<think>pienso</think> Hola") == "Hola"


# ---------- agente ----------


async def test_agent_saves_profile_and_answers(tmp_path: Path) -> None:
    model = ScriptedModel(
        call("guardar_datos_negocio", **PROFILE),
        say("¡Gracias! ¿Quieres que revise si las IA te recomiendan?"),
    )
    agent = make_agent(tmp_path, model)

    reply = await agent.handle(
        PHONE, "Soy Zapatillas Ñandú, vendo zapatillas para correr en Santiago, nandu.cl"
    )
    assert reply.job is None
    assert reply.messages == ["¡Gracias! ¿Quieres que revise si las IA te recomiendan?"]

    session = await agent.sessions.get(PHONE)
    assert session.business == "Zapatillas Ñandú"
    assert session.website == "https://nandu.cl"
    assert [m["role"] for m in session.history] == ["user", "assistant", "tool", "assistant"]

    # Las tools del registro y la regla de cuándo usarlas llegan al modelo.
    messages, tools = model.calls[1]
    names = {t["function"]["name"] for t in tools or []}
    assert {
        "guardar_datos_negocio",
        "diagnostico_marketing",
        "escribir_publicacion",
        "gmaps_analyze_competitors",
        "geo_analyze_brand",
        "geo_audit_website",
        "instagram_scrape_top_competitors",
    } <= names
    assert "diagnostico_marketing: Es la herramienta principal" in messages[0]["content"]
    assert "gmaps_analyze_competitors: Úsala por separado" in messages[0]["content"]
    assert "Negocio: Zapatillas Ñandú" in messages[0]["content"]


async def test_agent_runs_geo_tool_in_background(tmp_path: Path) -> None:
    model = ScriptedModel(
        call("guardar_datos_negocio", **PROFILE),
        say("¿Hago el análisis? Tarda unos minutos."),
        call("geo_analyze_brand", brand_name="Ñandú", prompts=["inventada por la IA"]),
        call("geo_audit_website", website="nandu.cl"),  # mientras corre la anterior
    )
    agent = make_agent(tmp_path, model)
    await agent.handle(PHONE, "hola, soy Zapatillas Ñandú…")

    reply = await agent.handle(PHONE, "sí, dale")
    assert reply.job is not None and reply.job.name == "geo_analyze_brand"
    # Se usan las preguntas estándar y los datos guardados, no lo que inventó el modelo.
    assert reply.job.steps[0].args["prompts"] == geo_prompts("zapatillas para correr", "Santiago")
    assert reply.job.steps[0].args["brand_name"] == "Zapatillas Ñandú"
    assert "preguntando a las IA" in reply.messages[0]

    busy = await agent.handle(PHONE, "revisa también mi web")
    assert busy.job is None and busy.messages == [BUSY]

    sender = FakeSender()
    await agent.run_job(PHONE, reply.job, sender)
    bodies = [b for _, b in sender.sent]
    assert all(to == PHONE for to, _ in sender.sent)
    assert "¿Te recomiendan las IA? — Zapatillas Ñandú" in bodies[0]
    assert "Tu web:" in bodies[0]

    session = await agent.sessions.get(PHONE)
    assert not session.is_busy()
    assert (
        "¿Te recomiendan las IA?" in session.history[-1]["content"]
    )  # el agente recuerda el resultado


async def test_tool_without_formatter_is_summarized_by_model(tmp_path: Path) -> None:
    model = ScriptedModel(say("*Resumen:* todo bien"))
    agent = make_agent(tmp_path, model)
    sender = FakeSender()
    await agent.run_job(
        PHONE, Job([Step("geo_audit_website", {"website": "https://nandu.cl"}, None)]), sender
    )
    assert sender.sent[0][1] == "*Resumen:* todo bien"


async def test_failed_tool_and_unknown_tool(tmp_path: Path) -> None:
    model = ScriptedModel(call("borrar_todo"), say("No puedo hacer eso."))
    agent = make_agent(tmp_path, model)
    reply = await agent.handle(PHONE, "borra todo")
    assert reply.job is None and reply.messages == ["No puedo hacer eso."]

    sender = FakeSender()
    await agent.run_job(PHONE, Job([Step("geo_audit_website", {"website": ""}, None)]), sender)
    assert sender.sent[0][1] == FAILED


async def test_diagnosis_needs_full_profile(tmp_path: Path) -> None:
    model = ScriptedModel(call("diagnostico_marketing"), say("¿Cómo se llama tu negocio?"))
    agent = make_agent(tmp_path, model)
    reply = await agent.handle(PHONE, "quiero mejorar mi marketing")
    assert reply.job is None and reply.messages == ["¿Cómo se llama tu negocio?"]
    tool_msg = (await agent.sessions.get(PHONE)).history[2]
    assert "faltan nombre del negocio, rubro, ciudad" in tool_msg["content"]


async def test_diagnosis_runs_maps_instagram_geo_in_order_and_advises(tmp_path: Path) -> None:
    advice = "*Tu negocio hoy:* tienes menos reseñas que tu competencia.\n1. Pide reseñas."
    model = ScriptedModel(
        call("guardar_datos_negocio", **VET_PROFILE),
        say("¿Hago el diagnóstico? Tarda unos minutos."),
        # El "sí" lanza el diagnóstico por regla, sin pasar por el modelo.
        say(advice),  # consejo final
    )
    agent = make_agent(tmp_path, model)
    await agent.handle(PHONE, "Soy la Clínica Veterinaria Cerro Alegre de Valparaíso")

    reply = await agent.handle(PHONE, "sí")
    assert reply.messages == [DIAGNOSIS_WORKING]
    assert reply.job is not None and reply.job.advise
    assert [s.tool_name for s in reply.job.steps] == list(PIPELINE)
    gmaps, ig, geo = (s.args for s in reply.job.steps)
    assert gmaps["pyme_type"] == ig["pyme_type"] == "veterinaria"
    assert gmaps["client_name"] == geo["brand_name"] == "Clínica Veterinaria Cerro Alegre"
    assert (await agent.sessions.get(PHONE)).busy_action == "diagnostico_marketing"

    invoked: list[str] = []
    original = agent.registry.invoke

    async def spy(name, args):
        invoked.append(name)
        return await original(name, args)

    agent.registry.invoke = spy  # type: ignore[method-assign]
    sender = FakeSender()
    await agent.run_job(PHONE, reply.job, sender)

    assert invoked == list(PIPELINE)
    bodies = [b for _, b in sender.sent]
    assert bodies == [
        "⏳ Paso 2 de 3: revisando Instagram…",
        "⏳ Paso 3 de 3: revisando las IA (ChatGPT, Gemini…)…",
        "Analicé tu ficha *Clínica Veterinaria Cerro Alegre*. "
        f"Si no es tu negocio, mándame el link de Maps.\n\n{advice}",
    ]
    # El consejo se pidió con lo esencial de las 3 fuentes, en orden.
    advice_input = model.calls[-1][0][1]["content"]
    i_maps = advice_input.index("## Google Maps")
    i_ig = advice_input.index("## Instagram")
    i_geo = advice_input.index("## las IA")
    assert i_maps < i_ig < i_geo
    assert "Promedio de la competencia" in advice_input
    assert "El negocio: 4.4 estrellas, 12 reseñas, 4 fotos" in advice_input
    assert "Negocio: Clínica Veterinaria Cerro Alegre" in advice_input

    session = await agent.sessions.get(PHONE)
    assert not session.is_busy()
    assert "[Datos del diagnóstico]" in session.history[-1]["content"]
    assert advice in session.history[-1]["content"]


async def test_diagnosis_without_model_sends_each_tool_detail(tmp_path: Path) -> None:
    agent = make_agent(tmp_path, ScriptedModel(say("")))  # el modelo no responde nada
    await agent.sessions.save(Session(phone=PHONE, **VET_PROFILE))
    session = await agent.sessions.get(PHONE)
    job = Job([agent._step(n, {}, session) for n in PIPELINE[:2]], advise=True)
    sender = FakeSender()
    await agent.run_job(PHONE, job, sender)
    bodies = [b for _, b in sender.sent]
    assert any("Google Maps" in b for b in bodies[1:])
    assert any("Instagram" in b for b in bodies[1:])


async def test_yes_after_offer_starts_diagnosis_without_model(tmp_path: Path) -> None:
    model = ScriptedModel()  # si se llamara al modelo respondería "ok", sin tarea
    agent = make_agent(tmp_path, model)
    offer = "Ya tengo todo. ¿Hago el diagnóstico de marketing? Tarda unos minutos."
    await agent.sessions.save(
        Session(
            phone=PHONE,
            **VET_PROFILE,
            history=[{"role": "user", "content": "no"}, {"role": "assistant", "content": offer}],
        )
    )
    reply = await agent.handle(PHONE, "Sí, dale!")
    assert model.calls == []
    assert reply.job is not None and reply.job.advise
    assert reply.messages == [DIAGNOSIS_WORKING]
    session = await agent.sessions.get(PHONE)
    assert session.busy_action == "diagnostico_marketing"
    roles = [m["role"] for m in session.history[-4:]]
    assert roles == ["user", "assistant", "tool", "assistant"]  # llamada registrada


async def test_yes_without_offer_or_profile_goes_to_model(tmp_path: Path) -> None:
    model = ScriptedModel(say("¿En qué ciudad atiendes?"))
    agent = make_agent(tmp_path, model)
    offer = {"role": "assistant", "content": "¿Hago el diagnóstico?"}
    await agent.sessions.save(Session(phone=PHONE, business="X", history=[offer]))
    reply = await agent.handle(PHONE, "sí")  # falta rubro y ciudad
    assert reply.job is None and len(model.calls) == 1

    # Después de un resultado guardado, un "ok" no relanza el diagnóstico.
    result = {"role": "assistant", "content": "[Datos del diagnóstico]\n... ¿Te ayudo?"}
    await agent.sessions.save(Session(phone=PHONE, **VET_PROFILE, history=[result]))
    reply = await agent.handle(PHONE, "ok")
    assert reply.job is None


async def test_model_promise_without_tool_call_still_starts_diagnosis(tmp_path: Path) -> None:
    model = ScriptedModel(say("Perfecto, te lo dejo en marcha. Te aviso cuando termine."))
    agent = make_agent(tmp_path, model)
    offer = "Con eso tengo lo necesario para el diagnóstico. Tarda unos minutos."
    await agent.sessions.save(
        Session(phone=PHONE, **VET_PROFILE, history=[{"role": "assistant", "content": offer}])
    )
    reply = await agent.handle(PHONE, "bueno, hazlo ahora mismo por favor gracias")
    assert len(model.calls) == 1  # no era un "sí" corto: decidió el modelo
    assert reply.job is not None and reply.job.advise
    assert reply.messages == [DIAGNOSIS_WORKING]


async def test_logs_follow_the_conversation(tmp_path: Path, caplog) -> None:
    import logging

    caplog.set_level(logging.INFO, logger="app.channels.whatsapp.bot")
    agent = make_agent(tmp_path, ScriptedModel(call("guardar_datos_negocio", city="Quilpué")))
    await agent.handle(PHONE, "Atiendo en Quilpué")
    text = caplog.text
    assert "Mensaje de …2222" in text and "56911112222" not in text
    assert "El modelo llamó a guardar_datos_negocio" in text


async def test_write_post_uses_diagnosis_and_supports_adjustments(tmp_path: Path) -> None:
    post = "¿Tu perro odia el veterinario? 🐶\nEn Cerro Alegre lo atendemos con calma.\n#vetvalpo"
    shorter = "Atención con calma para tu perro 🐶 #vetvalpo"
    model = ScriptedModel(
        call("escribir_publicacion", tema="atención sin estrés"),
        say(post),
        call("escribir_publicacion", ajustes="más corta"),
        say(shorter),
    )
    agent = make_agent(tmp_path, model)
    await agent.sessions.save(
        Session(phone=PHONE, **VET_PROFILE, last_diagnosis="El negocio: 12 reseñas, 4 fotos.")
    )

    reply = await agent.handle(PHONE, "escríbeme un post")
    assert reply.job is None
    assert reply.messages[1] == post  # el texto va solo en un mensaje, fácil de copiar
    prompt = model.calls[1][0][1]["content"]
    assert "12 reseñas, 4 fotos" in prompt and "atención sin estrés" in prompt
    assert (await agent.sessions.get(PHONE)).post_draft == post

    reply = await agent.handle(PHONE, "hazla más corta")
    assert reply.messages[1] == shorter
    assert post in model.calls[3][0][1]["content"]  # ajusta sobre la anterior


async def test_diagnosis_is_remembered_for_posts(tmp_path: Path) -> None:
    agent = make_agent(tmp_path, ScriptedModel(say("Consejo simple")))
    await agent.sessions.save(Session(phone=PHONE, **VET_PROFILE))
    session = await agent.sessions.get(PHONE)
    job = Job([agent._step(PIPELINE[0], {}, session)], advise=True)
    await agent.run_job(PHONE, job, FakeSender())
    saved = await agent.sessions.get(PHONE)
    assert saved.last_diagnosis and "Promedio de la competencia" in saved.last_diagnosis


def test_every_tool_follows_the_standard(tmp_path: Path) -> None:
    registry = _build_test_registry(tmp_path)
    assert {t.name for t in registry.list_tools()} == set(TOOL_CONFIGS)
    assert set(PIPELINE) <= set(TOOL_CONFIGS)
    for config in TOOL_CONFIGS.values():
        assert config.label and config.rule and config.working
        assert callable(config.prepare) and callable(config.digest)
        assert callable(config.format_result)


async def test_reset_clears_session(tmp_path: Path) -> None:
    agent = make_agent(tmp_path, ScriptedModel())
    await agent.sessions.save(
        Session(phone=PHONE, business="X", history=[{"role": "user", "content": "a"}])
    )
    reply = await agent.handle(PHONE, "Reiniciar")
    assert "empecemos de cero" in reply.messages[0]
    assert (await agent.sessions.get(PHONE)).business is None


def test_formatters() -> None:
    audit = format_audit(
        {
            "score": 70,
            "url": "https://x.cl",
            "checks": [
                {"status": "ok", "label": "HTTPS", "detail": "ok"},
                {"status": "fail", "label": "Schema", "detail": "falta"},
            ],
        }
    )[0]
    assert "70/100" in audit and "❌ *Schema*" in audit
    assert "Todavía" in format_instagram({"status": "in_progress", "data": None})[0]
    assert "No encontré competidores" in format_gmaps({"summary": {"total_competitors": 0}})[0]


# ---------- webhook de Meta (Cloud API) ----------

APP_SECRET = "meta-secret"
WA_ID = "56911112222"


def _meta_payload(text: str, message_id: str = "wamid.1") -> dict:
    return {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "changes": [
                    {
                        "value": {
                            "messaging_product": "whatsapp",
                            "messages": [
                                {
                                    "from": WA_ID,
                                    "id": message_id,
                                    "type": "text",
                                    "text": {"body": text},
                                }
                            ],
                        }
                    }
                ]
            }
        ],
    }


@pytest.fixture
def meta_client(tmp_path: Path):
    from app.channels.whatsapp import routes
    from app.channels.whatsapp.routes import get_meta_sender

    routes._seen_ids.clear()
    model = ScriptedModel(say("¡Hola! ¿Cómo se llama tu negocio?"))
    agent = make_agent(tmp_path, model)
    sender = FakeSender()
    settings = Settings(
        _env_file=None, meta_wa_verify_token="verificame", meta_app_secret=APP_SECRET
    )
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_agent] = lambda: agent
    app.dependency_overrides[get_meta_sender] = lambda: sender
    try:
        yield TestClient(app), sender
    finally:
        app.dependency_overrides.clear()


def _meta_post(client: TestClient, payload: dict, secret: str = APP_SECRET):
    import hashlib
    import hmac
    import json

    body = json.dumps(payload).encode()
    signature = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return client.post(
        "/api/v1/whatsapp/meta/webhook",
        content=body,
        headers={"Content-Type": "application/json", "X-Hub-Signature-256": signature},
    )


def test_meta_verification(meta_client) -> None:
    client, _ = meta_client
    url = "/api/v1/whatsapp/meta/webhook"
    ok = client.get(
        url,
        params={
            "hub.mode": "subscribe",
            "hub.verify_token": "verificame",
            "hub.challenge": "12345",
        },
    )
    assert ok.status_code == 200 and ok.text == "12345"
    bad = client.get(
        url, params={"hub.mode": "subscribe", "hub.verify_token": "otro", "hub.challenge": "1"}
    )
    assert bad.status_code == 403


def test_meta_webhook_replies_and_ignores_duplicates(meta_client) -> None:
    client, sender = meta_client
    assert _meta_post(client, _meta_payload("hola"), secret="malo").status_code == 403

    assert _meta_post(client, _meta_payload("hola")).status_code == 200
    assert sender.sent == [(WA_ID, "¡Hola! ¿Cómo se llama tu negocio?")]

    _meta_post(client, _meta_payload("hola"))  # reintento de Meta con el mismo id
    assert len(sender.sent) == 1

    status_only = {"entry": [{"changes": [{"value": {"statuses": [{"status": "read"}]}}]}]}
    assert _meta_post(client, status_only).status_code == 200
    assert len(sender.sent) == 1
