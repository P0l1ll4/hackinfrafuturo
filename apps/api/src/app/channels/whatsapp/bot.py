"""Agente conversacional de WhatsApp: habla con el cliente y ejecuta los Agent Tools.

Flujo principal: reunir los datos del negocio y lanzar el diagnóstico (`diagnostico_marketing`),
que corre en segundo plano Google Maps → Instagram → IA y termina con UN consejo simple.
Las tools también pueden pedirse por separado según las reglas de `actions.TOOL_CONFIGS`.
El resultado se envía al cliente al terminar y queda en el historial del agente.
"""

import json
import logging
import re
import time
from dataclasses import dataclass
from typing import Any

from app.agents.tools.registry import ToolRegistry
from app.channels.whatsapp.actions import (
    ADVICE_PROMPT,
    DEFAULT_RULE,
    DIAGNOSIS_RULE,
    DIAGNOSIS_SCHEMA,
    DIAGNOSIS_TOOL,
    DIAGNOSIS_WORKING,
    PIPELINE,
    POST_INTRO,
    POST_OUTRO,
    POST_PROMPT,
    POST_RULE,
    POST_SCHEMA,
    POST_TOOL,
    REQUIRED_PROFILE,
    TOOL_CONFIGS,
    ToolConfig,
)
from app.channels.whatsapp.llm import ChatModel, ChatReply, ToolCall
from app.channels.whatsapp.meta_client import Sender
from app.channels.whatsapp.sessions import Session, SessionStore, now
from app.core.logging import log_event
from app.modules.geo.detector import normalize

logger = logging.getLogger(__name__)

RESET_WORDS = {"reiniciar", "/reset"}
MAX_STEPS = 4  # vueltas modelo → tool local → modelo por mensaje
CONTEXT_MESSAGES = 20  # historial que se envía al modelo

FAILED = "Uy, no pude terminar esa tarea 😕. Prueba de nuevo en un rato."
FALLBACK = "Perdón, tuve un problema para responderte. ¿Me lo repites en un momento?"
BUSY = "Sigo trabajando en tu consulta anterior ⏳. Te escribo apenas termine."
WELCOME_RESET = "Listo, empecemos de cero. ¿Cómo se llama tu negocio?"

# Respuestas cortas de "sí" a la oferta del diagnóstico: arranca sin depender del modelo.
YES_WORDS = {
    "si",
    "sii",
    "siii",
    "sip",
    "claro",
    "dale",
    "ok",
    "okay",
    "okey",
    "ya",
    "bueno",
    "perfecto",
    "de",
    "una",
    "hagamoslo",
    "hazlo",
    "hacelo",
    "hagalo",
    "vamos",
    "adelante",
    "por",
    "favor",
    "porfa",
    "porfavor",
    "obvio",
    "listo",
    "va",
    "genial",
    "excelente",
    "me",
    "parece",
    "bien",
    "quiero",
    "lo",
    "porfis",
    "sale",
}
# Frases con que el modelo "promete" haber lanzado el diagnóstico sin llamar a la herramienta.
PROMISE_PATTERN = re.compile(
    r"(en marcha|te aviso cuando|te escribo cuando|te escribo apenas|te aviso apenas|"
    r"ya (lo )?(empece|comence|inicie|lance)|(estoy|voy a) (iniciando|comenzando|empezando)|"
    r"iniciando el diagnostico|comenzando el diagnostico|ya estoy revisando)"
)

SAVE_PROFILE_TOOL = "guardar_datos_negocio"
SAVE_PROFILE_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": SAVE_PROFILE_TOOL,
        "description": "Guarda o corrige los datos del negocio del cliente. Envía solo los campos que el cliente dio.",
        "parameters": {
            "type": "object",
            "properties": {
                "business": {"type": "string", "description": "Nombre del negocio"},
                "category": {
                    "type": "string",
                    "description": "Rubro, como lo buscaría un cliente (ej. 'veterinaria')",
                },
                "city": {"type": "string", "description": "Ciudad o comuna donde atiende"},
                "website": {"type": "string", "description": "Página web, si tiene"},
            },
        },
    },
}

SYSTEM_PROMPT = """Eres el asistente por WhatsApp de una plataforma de marketing para pymes y minipymes de Chile y Latinoamérica.
Ayudas al dueño del negocio a mejorar su marketing: revisas a su competencia en Google Maps e Instagram y si las IA (ChatGPT, Gemini…) lo recomiendan, y le das consejos simples y baratos que cualquiera entiende.

Flujo:
1. Saluda y pide los datos del negocio que falten.
2. Con los datos listos, ofrece el diagnóstico de marketing (tarda unos minutos) y, si acepta, llama a diagnostico_marketing.
3. Después del diagnóstico, responde dudas sobre el consejo y ayuda a ponerlo en práctica: ofrece escribirle una publicación para Instagram (escribir_publicacion) o un mensaje.

Estilo:
- Español cercano y simple, sin tecnicismos. Mensajes cortos (máximo 5-6 líneas). Formato WhatsApp: *negrita*, sin Markdown de títulos ni tablas.
- Una pregunta a la vez.

Datos del negocio:
- Necesitas: nombre del negocio, rubro (como lo buscaría un cliente), ciudad o comuna y página web (opcional).
- Si falta alguno, pídelo de a uno. Cada vez que el cliente dé o corrija un dato, llama a guardar_datos_negocio.

Cuándo ejecutar cada herramienta (reglas obligatorias):
{rules}
- Nunca ejecutes una herramienta que el cliente no haya pedido o aceptado. Solo una a la vez.
- No corras Google Maps, Instagram o IA por separado para armar tú el diagnóstico: diagnostico_marketing ya las corre en orden.
- Nunca inventes resultados, cifras ni competidores. El sistema envía los resultados al cliente cuando la herramienta termina; tú puedes comentarlos después.
- Si una herramienta está en curso, pide al cliente que espere.
- Si te preguntan algo fuera de tema, responde breve y vuelve a lo que puedes hacer.

Datos guardados del negocio:
{profile}
{busy}"""


@dataclass
class Step:
    tool_name: str
    args: dict[str, Any]
    config: ToolConfig | None


@dataclass
class Job:
    """Una tool sola (`steps` de 1) o el diagnóstico (`advise`: pasos en orden + consejo)."""

    steps: list[Step]
    advise: bool = False
    profile: str = ""

    @property
    def name(self) -> str:
        return DIAGNOSIS_TOOL if self.advise else self.steps[0].tool_name


@dataclass
class Reply:
    messages: list[str]
    job: Job | None = None


class WhatsAppAgent:
    def __init__(self, sessions: SessionStore, registry: ToolRegistry, model: ChatModel) -> None:
        self.sessions = sessions
        self.registry = registry
        self.model = model

    # ---------- turno de conversación ----------

    async def handle(self, phone: str, text: str) -> Reply:
        async with self.sessions.lock(phone):
            session = await self.sessions.get(phone)
            _log("wa_message_in", f"Mensaje de {_mask(phone)}: {_clip(text, 200)!r}", phone=phone)
            if normalize(text.strip()) in RESET_WORDS:
                await self.sessions.save(Session(phone=phone))
                _log("wa_reset", f"Sesión reiniciada para {_mask(phone)}", phone=phone)
                return Reply([WELCOME_RESET])

            accepts_offer = self._accepts_diagnosis_offer(session, text)
            session.add({"role": "user", "content": text.strip() or "(mensaje sin texto)"})
            try:
                if accepts_offer:
                    _log(
                        "wa_diagnosis_by_rule",
                        f"{_mask(phone)} aceptó el diagnóstico: se lanza sin pasar por el modelo",
                        phone=phone,
                    )
                    reply = self._start_diagnosis(session)
                else:
                    reply = await self._think(session)
            except Exception:
                logger.exception("El agente de WhatsApp falló")
                reply = Reply([FALLBACK])
            await self.sessions.save(session)
            _log(
                "wa_reply",
                f"Respuesta a {_mask(phone)}: {len(reply.messages)} mensaje(s)"
                + (f", tarea {reply.job.name}" if reply.job else ""),
                phone=phone,
                job=reply.job.name if reply.job else None,
            )
            return reply

    async def _think(self, session: Session) -> Reply:
        for _ in range(MAX_STEPS):
            answer = await self.model.chat(self._messages(session), self._tools())
            if not answer.tool_calls:
                text = answer.content or FALLBACK
                if self._promised_diagnosis(session, text):
                    # El modelo dijo que lo lanzó pero no llamó a la herramienta: se lanza igual.
                    _log(
                        "wa_diagnosis_by_promise",
                        f"El modelo prometió el diagnóstico sin llamarlo ({_clip(text, 120)!r}): "
                        "se lanza igual",
                        phone=session.phone,
                    )
                    return self._start_diagnosis(session)
                session.add({"role": "assistant", "content": text})
                return Reply([text])

            call = answer.tool_calls[0]  # una herramienta por turno
            _log(
                "wa_model_tool_call",
                f"El modelo llamó a {call.name} con {_clip(json.dumps(call.arguments, ensure_ascii=False), 200)}",
                phone=session.phone,
                tool_name=call.name,
            )
            session.add(_assistant_call(answer, call))

            if call.name == SAVE_PROFILE_TOOL:
                session.add(_tool_result(call, self._save_profile(session, call.arguments)))
                continue

            if call.name == POST_TOOL:
                return await self._write_post(session, call)

            if call.name != DIAGNOSIS_TOOL and call.name not in self._tool_names():
                session.add(_tool_result(call, f"La herramienta {call.name} no existe."))
                continue

            if call.name == DIAGNOSIS_TOOL and (missing := _missing_profile(session)):
                session.add(_tool_result(call, f"No ejecutada: faltan {', '.join(missing)}."))
                continue

            if session.is_busy():
                session.add(_tool_result(call, "No ejecutada: ya hay una tarea en curso."))
                session.add({"role": "assistant", "content": BUSY})
                return Reply([BUSY])

            if call.name == DIAGNOSIS_TOOL:
                return self._start_diagnosis(session, call)

            job = Job([self._step(call.name, call.arguments, session)])
            config = job.steps[0].config
            working = (config.working if config else None) or answer.content or "Estoy en eso…"
            return self._launch(session, call, job, working)

        session.add({"role": "assistant", "content": FALLBACK})
        return Reply([FALLBACK])

    # ---------- diagnóstico ----------

    # ---------- publicación para Instagram ----------

    async def _write_post(self, session: Session, call: ToolCall) -> Reply:
        if not (session.business and session.category):
            session.add(_tool_result(call, "No ejecutada: faltan nombre del negocio y rubro."))
            session.add(
                {"role": "assistant", "content": "¿Cómo se llama tu negocio y de qué rubro es?"}
            )
            return Reply(["¿Cómo se llama tu negocio y de qué rubro es?"])

        tema = str(call.arguments.get("tema") or "").strip()
        ajustes = str(call.arguments.get("ajustes") or "").strip()
        parts = [f"Negocio:\n{_profile_text(session)}"]
        if session.last_diagnosis:
            parts.append(f"Datos del diagnóstico:\n{_clip(session.last_diagnosis, 3000)}")
        parts.append(f"Tema pedido: {tema or 'libre: lo que más le sirva al negocio ahora'}")
        if ajustes and session.post_draft:
            parts.append(
                f"Publicación anterior:\n{session.post_draft}\n\nCambios pedidos: {ajustes}"
            )

        answer = await self.model.chat(
            [
                {"role": "system", "content": POST_PROMPT},
                {"role": "user", "content": "\n\n".join(parts)},
            ]
        )
        post = (answer.content or "").strip().strip('"')
        if not post:
            session.add(_tool_result(call, "No se pudo escribir la publicación."))
            session.add({"role": "assistant", "content": FALLBACK})
            return Reply([FALLBACK])

        session.post_draft = post
        _log(
            "wa_post_written", f"Publicación escrita ({len(post)} caracteres)", phone=session.phone
        )
        session.add(_tool_result(call, "Publicación enviada al cliente."))
        session.add({"role": "assistant", "content": f"{POST_INTRO}\n\n{post}\n\n{POST_OUTRO}"})
        return Reply([POST_INTRO, post, POST_OUTRO])

    def _can_diagnose(self, session: Session) -> bool:
        return not session.is_busy() and not _missing_profile(session)

    def _accepts_diagnosis_offer(self, session: Session, text: str) -> bool:
        """El bot acaba de ofrecer el diagnóstico y el cliente responde un "sí" corto."""
        if not self._can_diagnose(session):
            return False
        words = re.findall(r"[a-z]+", normalize(text))
        if not (1 <= len(words) <= 4 and all(w in YES_WORDS for w in words)):
            return False
        last = next((m for m in reversed(session.history) if m.get("role") == "assistant"), None)
        offer = normalize(str((last or {}).get("content") or ""))
        # Tiene que ser una pregunta que ofrece el diagnóstico, no un resultado guardado ("[Datos…").
        return "diagnostico" in offer and "?" in offer and not offer.startswith("[")

    def _promised_diagnosis(self, session: Session, text: str) -> bool:
        if not self._can_diagnose(session):
            return False
        recent = " ".join(
            str(m.get("content") or "") for m in session.history[-4:] if m.get("role") != "tool"
        )
        return bool(PROMISE_PATTERN.search(normalize(text))) and (
            "diagnostico" in normalize(recent + " " + text)
        )

    def _start_diagnosis(self, session: Session, call: ToolCall | None = None) -> Reply:
        if call is None:
            # Se registra como si el modelo la hubiera llamado: el historial queda coherente.
            call = ToolCall(id=f"auto_{int(time.time() * 1000)}", name=DIAGNOSIS_TOOL, arguments={})
            session.add(_assistant_call(ChatReply(), call))
        job = Job(
            [self._step(name, {}, session) for name in PIPELINE if name in self._tool_names()],
            advise=True,
            profile=_profile_text(session),
        )
        return self._launch(session, call, job, DIAGNOSIS_WORKING)

    def _launch(self, session: Session, call: ToolCall, job: Job, working: str) -> Reply:
        session.busy_action, session.busy_since = job.name, now()
        session.add(
            _tool_result(call, "En ejecución. El resultado se enviará al cliente al terminar.")
        )
        session.add({"role": "assistant", "content": working})
        return Reply([working], job=job)

    # ---------- tareas largas ----------

    async def run_job(self, phone: str, job: Job, sender: Sender) -> None:
        """Ejecuta los pasos en orden (pueden tardar minutos) y envía el resultado al cliente."""
        started = time.monotonic()
        _log(
            "wa_job_started",
            f"Tarea {job.name} para {_mask(phone)}: {[s.tool_name for s in job.steps]}",
            phone=phone,
            job=job.name,
        )
        results: dict[str, dict[str, Any]] = {}
        for i, step in enumerate(job.steps):
            if job.advise and i > 0:
                label = step.config.label if step.config else step.tool_name
                await send_all(
                    sender, phone, [f"⏳ Paso {i + 1} de {len(job.steps)}: revisando {label}…"]
                )
            step_started = time.monotonic()
            data = await self._run_step(step)
            if data is not None:
                results[step.tool_name] = data
            _log(
                "wa_job_step",
                f"Paso {i + 1}/{len(job.steps)} {step.tool_name}: "
                f"{'ok' if data is not None else 'FALLÓ'} en {time.monotonic() - step_started:.1f} s",
                phone=phone,
                tool_name=step.tool_name,
                ok=data is not None,
            )
            if data is not None and step.config and step.config.needs_user(data):
                # El paso necesita una respuesta del cliente: se corta el diagnóstico y se le
                # envía la pregunta de ese paso, como si lo hubiera pedido solo.
                job = Job([step])
                break

        diagnosis: str | None = None
        try:
            if job.advise:
                messages, memory, facts = await self._advise(job, results)
                diagnosis = facts or None
            else:
                messages = await self._present(job.steps[0], results.get(job.steps[0].tool_name))
                memory = "\n\n".join(messages)
        except Exception:
            logger.exception("Error preparando la respuesta de %s", job.name)
            messages = [FAILED]
            memory = FAILED

        async with self.sessions.lock(phone):
            session = await self.sessions.get(phone)
            session.busy_action = session.busy_since = None
            if job.advise and diagnosis:
                session.last_diagnosis = diagnosis
            # El agente recuerda lo que se le envió al cliente, para poder comentarlo después.
            session.add({"role": "assistant", "content": _clip(memory, 4000)})
            await self.sessions.save(session)

        await send_all(sender, phone, messages)
        _log(
            "wa_job_finished",
            f"Tarea {job.name} para {_mask(phone)} terminada en "
            f"{time.monotonic() - started:.1f} s: {len(results)}/{len(job.steps)} pasos ok, "
            f"{len(messages)} mensaje(s) enviados",
            phone=phone,
            job=job.name,
        )

    async def _run_step(self, step: Step) -> dict[str, Any] | None:
        try:
            result = await self.registry.invoke(step.tool_name, step.args)
        except Exception:
            logger.exception("Error ejecutando %s desde WhatsApp", step.tool_name)
            return None
        if not result.ok or result.data is None:
            logger.warning("Tool %s falló desde WhatsApp: %s", step.tool_name, result.error)
            return None
        return result.data

    async def _present(self, step: Step, data: dict[str, Any] | None) -> list[str]:
        """Resultado de una tool pedida sola: su formateador o, si no tiene, un resumen del modelo."""
        if data is None:
            return [FAILED]
        if step.config:
            return step.config.format_result(data)
        return [await self._summarize(step.tool_name, data)]

    async def _advise(
        self, job: Job, results: dict[str, dict[str, Any]]
    ) -> tuple[list[str], str, str]:
        """Junta lo esencial de cada paso y pide al modelo UN consejo simple de marketing."""
        if not results:
            return [FAILED], FAILED, ""
        sections = []
        for step in job.steps:
            label = step.config.label if step.config else step.tool_name
            data = results.get(step.tool_name)
            if data is None:
                body = "Sin datos (no se pudo revisar)."
            elif step.config:
                body = step.config.digest(data)
            else:
                body = _clip(json.dumps(data, ensure_ascii=False), 3000)
            sections.append(f"## {label}\n{body}")
        facts = "\n\n".join(sections)
        memory_facts = f"[Datos del diagnóstico]\n{facts}"

        try:
            answer = await self.model.chat(
                [
                    {"role": "system", "content": ADVICE_PROMPT},
                    {"role": "user", "content": f"Negocio:\n{job.profile}\n\n{facts}"},
                ]
            )
            advice = (answer.content or "").strip()
        except Exception:
            logger.exception("No se pudo generar el consejo del diagnóstico")
            advice = ""
        if advice:
            _log("wa_advice_ready", f"Consejo generado ({len(advice)} caracteres)")
            notices = [
                n
                for step in job.steps
                if step.config and step.config.notice and step.tool_name in results
                if (n := step.config.notice(results[step.tool_name]))
            ]
            advice = "\n\n".join([*notices, advice])
            return [advice], f"{memory_facts}\n\n[Consejo enviado]\n{advice}", facts

        logger.warning("El modelo no generó el consejo: se envía el detalle de cada paso")
        # Sin modelo: se envía el detalle de cada paso con su formateador estándar.
        messages = [
            m
            for step in job.steps
            if step.config and step.tool_name in results
            for m in step.config.format_result(results[step.tool_name])
        ] or [FAILED]
        return messages, f"{memory_facts}\n\n[Enviado]\n" + "\n\n".join(messages), facts

    async def _summarize(self, tool_name: str, data: dict[str, Any]) -> str:
        """Para tools sin formateador propio: el modelo resume el resultado para WhatsApp."""
        answer: ChatReply = await self.model.chat(
            [
                {
                    "role": "system",
                    "content": "Resume para el dueño de una pyme, por WhatsApp (máx. 10 líneas, *negrita*, sin tablas), "
                    "el resultado de la herramienta. Solo usa datos del resultado; termina con 1 o 2 acciones concretas.",
                },
                {
                    "role": "user",
                    "content": f"Herramienta: {tool_name}\nResultado JSON:\n{_clip(json.dumps(data, ensure_ascii=False), 12000)}",
                },
            ]
        )
        return answer.content or FAILED

    # ---------- piezas ----------

    def _tool_names(self) -> set[str]:
        return {t.name for t in self.registry.list_tools()}

    def _tools(self) -> list[dict[str, Any]]:
        return [
            SAVE_PROFILE_SCHEMA,
            DIAGNOSIS_SCHEMA,
            POST_SCHEMA,
            *self.registry.to_openai_tools(),
        ]

    def _step(self, name: str, args: dict[str, Any], session: Session) -> Step:
        config = TOOL_CONFIGS.get(name)
        return Step(name, config.prepare(args, session) if config else args, config)

    def _messages(self, session: Session) -> list[dict[str, Any]]:
        rules = "\n".join(
            [f"- {DIAGNOSIS_TOOL}: {DIAGNOSIS_RULE}", f"- {POST_TOOL}: {POST_RULE}"]
            + [
                f"- {t.name}: {(TOOL_CONFIGS[t.name].rule if t.name in TOOL_CONFIGS else DEFAULT_RULE)}"
                for t in self.registry.list_tools()
            ]
        )
        profile = _profile_text(session)
        busy = f"\nHay una tarea en curso: {session.busy_action}." if session.is_busy() else ""
        system = SYSTEM_PROMPT.format(rules=rules, profile=profile, busy=busy)
        history = [m for m in session.history[-CONTEXT_MESSAGES:]]
        # El recorte no debe empezar con un resultado de tool sin su llamada.
        while history and history[0].get("role") != "user":
            history.pop(0)
        return [{"role": "system", "content": system}, *history]

    @staticmethod
    def _save_profile(session: Session, args: dict[str, Any]) -> str:
        for field in ("business", "category", "city"):
            if value := str(args.get(field) or "").strip():
                setattr(session, field, value[:120])
        if website := str(args.get("website") or "").strip():
            if normalize(website) in {"no", "no tengo", "ninguna"}:
                session.website = None
            else:
                session.website = (
                    website if website.startswith(("http://", "https://")) else f"https://{website}"
                )
        return "Datos guardados."


def _assistant_call(answer: ChatReply, call: ToolCall) -> dict[str, Any]:
    return {
        "role": "assistant",
        "content": answer.content or None,
        "tool_calls": [
            {
                "id": call.id,
                "type": "function",
                "function": {
                    "name": call.name,
                    "arguments": json.dumps(call.arguments, ensure_ascii=False),
                },
            }
        ],
    }


def _profile_text(session: Session) -> str:
    return "\n".join(
        f"- {label}: {value or '(falta)'}"
        for label, value in [
            ("Negocio", session.business),
            ("Rubro", session.category),
            ("Ciudad", session.city),
            ("Web", session.website),
        ]
    )


def _missing_profile(session: Session) -> list[str]:
    return [label for field, label in REQUIRED_PROFILE.items() if not getattr(session, field)]


async def send_all(sender: Sender, phone: str, messages: list[str]) -> None:
    for message in messages:
        try:
            await sender.send(phone, message)
        except Exception:
            logger.exception("No se pudo enviar el mensaje de WhatsApp a %s", _mask(phone))
            return
        _log("wa_message_out", f"Enviado a {_mask(phone)}: {_clip(message, 120)!r}", phone=phone)


def _mask(phone: str) -> str:
    """Solo los últimos 4 dígitos en los logs."""
    return f"…{phone[-4:]}" if len(phone) > 4 else phone


def _log(event: str, message: str, **context: Any) -> None:
    if "phone" in context:
        context["phone"] = _mask(context["phone"])
    log_event(logger, logging.INFO, event, message, **context)


def _tool_result(call: ToolCall, content: str) -> dict[str, Any]:
    return {"role": "tool", "tool_call_id": call.id, "content": content}


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"
