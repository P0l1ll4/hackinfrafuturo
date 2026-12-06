"""Configuración de las Agent Tools en el canal WhatsApp.

Todas las tools siguen el mismo estándar (`ToolConfig`):
- `label`: nombre corto que entiende el cliente ("Google Maps").
- `rule`: cuándo puede llamarla el agente por separado (va al system prompt).
- `working`: aviso inmediato al cliente mientras corre (cuando se pide sola).
- `prepare`: completa/corrige los argumentos con los datos guardados del negocio.
- `digest`: hechos clave en texto plano, insumo del consejo final del diagnóstico.
- `format_result`: mensajes de WhatsApp con el detalle, cuando se pide sola.
- `needs_user`: si el resultado es una pregunta al cliente (ej. cuál es su ficha de Maps);
  el diagnóstico se corta ahí y se envía `format_result`.
- `notice`: aviso opcional que se antepone, tal cual, al consejo del diagnóstico.

El flujo principal es el diagnóstico (`DIAGNOSIS_TOOL`): corre `PIPELINE` en orden
(Google Maps → Instagram → IA) y con los `digest` de cada una se escribe UN consejo simple.

Para una tool nueva: registrarla en `app.agents.tools.registry`, sumar su `ToolConfig`
y, si debe ser parte del diagnóstico, agregarla a `PIPELINE`.
"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from app.channels.whatsapp.sessions import Session
from app.core.config import get_settings

PRIORITY = {"alta": "🔴", "media": "🟡", "baja": "🟢"}
STATUS = {"ok": "✅", "warn": "⚠️", "fail": "❌"}

Args = dict[str, Any]
Data = dict[str, Any]


def _never(_: Data) -> bool:
    return False


@dataclass(frozen=True)
class ToolConfig:
    label: str
    rule: str
    working: str
    prepare: Callable[[Args, Session], Args]
    digest: Callable[[Data], str]
    format_result: Callable[[Data], list[str]]
    needs_user: Callable[[Data], bool] = _never
    notice: Callable[[Data], str | None] | None = None


# ---------- Google Maps: competencia local ----------


def prepare_gmaps(args: Args, s: Session) -> Args:
    return {
        **args,
        "pyme_type": s.category or args.get("pyme_type"),
        "city": s.city or args.get("city"),
        "client_name": s.business or args.get("client_name"),
    }


GMAPS_QUESTION_STATUSES = {"ambiguous", "not_found"}
GMAPS_CHOICE_RULE = (
    "Úsala también, sin esperar al diagnóstico, cuando el cliente responda a las opciones de su "
    "negocio en Google Maps (client_choice con su respuesta tal cual, ej. '2' o 'la de Reñaca'), "
    "mande el link de su ficha de Maps (client_maps_url) o la dirección del local (client_location). "
    "Cuando su negocio quede confirmado, ofrécele retomar el diagnóstico."
)


def gmaps_needs_user(data: Data) -> bool:
    return data.get("status") in GMAPS_QUESTION_STATUSES


def gmaps_match_notice(data: Data) -> str | None:
    """Aviso de qué ficha se analizó cuando la eligió el sistema o el cliente entre opciones."""
    match = data.get("match") or {}
    if match.get("method") not in {"search", "choice"}:
        return None
    address = f" ({match['address']})" if match.get("address") else ""
    return (
        f"Analicé tu ficha *{match.get('name')}*{address}. "
        "Si no es tu negocio, mándame el link de Maps."
    )


def _gmaps_question(data: Data) -> list[str]:
    lines = [data.get("message") or "No pude confirmar cuál es tu negocio en Google Maps."]
    for i, c in enumerate(data.get("candidates") or [], start=1):
        address = f" — {c['address']}" if c.get("address") else ""
        lines.append(f"{i}. *{c.get('name')}*{address} ({c.get('rating', 0):.1f}⭐)")
    return ["\n".join(lines)]


def _gmaps_top(data: Data, n: int = 3) -> list[dict[str, Any]]:
    competitors = [c for c in data.get("competitors") or [] if c.get("place")]
    competitors.sort(key=lambda c: c["place"].get("maps_rank_position") or 999)
    return competitors[:n]


def digest_gmaps(data: Data) -> str:
    s = data.get("summary") or {}
    lines = [
        f"Competidores revisados: {s.get('total_competitors', 0)}.",
        f"Promedio de la competencia: {s.get('avg_rating', 0):.1f} estrellas, "
        f"{s.get('avg_reviews_count', 0):.0f} reseñas, {s.get('avg_photos_count', 0):.0f} fotos, "
        f"responden el {s.get('avg_owner_response_rate', 0):.0f} % de las reseñas, "
        f"{s.get('pct_with_website', 0):.0f} % tiene web, "
        f"{s.get('pct_with_opening_hours', 0):.0f} % muestra horario.",
    ]
    if mine := data.get("client_benchmark"):
        p = mine.get("place") or {}
        rank = p.get("maps_rank_position")
        lines.append(
            f"El negocio: {p.get('rating', 0):.1f} estrellas, {p.get('reviews_count', 0)} reseñas, "
            f"{p.get('photos_count', 0)} fotos, responde el {mine.get('owner_response_rate', 0):.0f} % "
            f"de las reseñas, {mine.get('reviews_per_month', 0):.1f} reseñas nuevas al mes, "
            f"{'con' if p.get('website') else 'sin'} web, "
            f"{'con' if p.get('opening_hours') else 'sin'} horario"
            + (f", aparece en el puesto {rank} al buscar." if rank else ".")
        )
    else:
        lines.append(
            "El negocio NO apareció en Google Maps entre los resultados del rubro "
            "(puede no tener ficha o estar con otro nombre)."
        )
    top = [
        f"{c['place'].get('name')} ({c['place'].get('rating', 0):.1f} estrellas, "
        f"{c['place'].get('reviews_count', 0)} reseñas)"
        for c in _gmaps_top(data)
    ]
    if top:
        lines.append("Los primeros al buscar: " + "; ".join(top) + ".")
    if gaps := s.get("profile_gap_highlights"):
        lines.append("Observaciones: " + " ".join(gaps[:4]))
    return "\n".join(lines)


def format_gmaps(data: Data) -> list[str]:
    if gmaps_needs_user(data):
        return _gmaps_question(data)
    s = data.get("summary") or {}
    if not s.get("total_competitors"):
        return ["No encontré competidores de tu rubro en Google Maps para esa ciudad."]
    lines = [
        f"*Tu competencia en Google Maps: {s.get('pyme_type')} en {s.get('city')}*",
        "",
        f"En promedio tienen *{s.get('avg_rating', 0):.1f}⭐* y "
        f"*{s.get('avg_reviews_count', 0):.0f} reseñas*.",
    ]
    if mine := data.get("client_benchmark"):
        p = mine.get("place") or {}
        lines.append(
            f"Tú tienes *{p.get('rating', 0):.1f}⭐* y *{p.get('reviews_count', 0)} reseñas*."
        )
    else:
        lines.append("No encontré tu negocio en Google Maps 👀.")
    if top := _gmaps_top(data):
        lines += ["", "*Los primeros al buscar:*"]
        lines += [
            f"{i}. {c['place'].get('name')} — {c['place'].get('rating', 0):.1f}⭐ "
            f"({c['place'].get('reviews_count', 0)} reseñas)"
            for i, c in enumerate(top, start=1)
        ]
    if notice := gmaps_match_notice(data):
        lines += ["", notice]
    return ["\n".join(lines)]


# ---------- Instagram: competencia local ----------


def prepare_instagram(args: Args, s: Session) -> Args:
    return {
        **args,
        "pyme_type": args.get("pyme_type") or s.category,
        "city": args.get("city") or s.city,
        "mode": args.get("mode") or "both",
    }


def _ig_businesses(data: Data) -> list[dict[str, Any]] | None:
    dataset = data.get("data")
    if data.get("status") != "ready" or not dataset:
        return None
    return dataset.get("businesses") or []


def digest_instagram(data: Data) -> str:
    businesses = _ig_businesses(data)
    if businesses is None:
        return "Sin datos de Instagram (todavía se están reuniendo)."
    if not businesses:
        return "No se encontraron cuentas del rubro en esa ciudad."
    lines = []
    for b in businesses:
        posts = b.get("posts") or []
        line = f"@{b.get('ig_handle')}: {b.get('followers_count', 0)} seguidores"
        if b.get("is_user_owned"):
            line += " (es la cuenta del propio negocio)"
        if posts:
            likes = sum(p["metrics"]["likes"] for p in posts) / len(posts)
            comments = sum(p["metrics"]["comments"] for p in posts) / len(posts)
            reels = sum(1 for p in posts if p.get("type") == "reel")
            best = max(posts, key=lambda p: p["metrics"]["likes"] + p["metrics"]["comments"])
            line += (
                f", {len(posts)} publicaciones revisadas ({reels} reels), "
                f"promedio {likes:.0f} me gusta y {comments:.0f} comentarios. "
                f'Su publicación con más interacción: "{_clip(" ".join(best.get("caption", "").split()), 140)}"'
            )
        lines.append(line)
    return "Cuentas locales más seguidas:\n" + "\n".join(lines)


def format_instagram(data: Data) -> list[str]:
    businesses = _ig_businesses(data)
    if businesses is None:
        return ["Todavía estoy reuniendo los datos de Instagram. Vuelve a pedirlo en unos minutos."]
    meta = (data.get("data") or {}).get("metadata", {})
    if not businesses:
        return [
            f"No encontré cuentas de {meta.get('pyme_type')} en {meta.get('city')} en Instagram."
        ]

    lines = [f"*Top en Instagram: {meta.get('pyme_type')} en {meta.get('city')}*"]
    for i, b in enumerate(businesses, start=1):
        posts = b.get("posts", [])
        lines += ["", f"{i}. *{b.get('name') or b.get('ig_handle')}* (@{b.get('ig_handle')})"]
        lines.append(
            f"   {b.get('followers_count', 0):,} seguidores · {len(posts)} publicaciones revisadas".replace(
                ",", "."
            )
        )
        if posts:
            likes = sum(p["metrics"]["likes"] for p in posts) / len(posts)
            best = max(posts, key=lambda p: p["metrics"]["likes"] + p["metrics"]["comments"])
            lines.append(f"   Promedio {likes:.0f} me gusta. Su mejor post: {best.get('url')}")
    lines += ["", "Mira qué publican los que más interactúan y adapta esas ideas a tu negocio."]
    return ["\n".join(lines)]


# ---------- GEO: ¿me recomiendan las IA? ----------


def geo_prompts(category: str, city: str) -> list[str]:
    """Preguntas fijas como las haría un cliente (no se generan con IA: cero coste y predecibles)."""
    return [
        f"¿Qué {category} me recomiendas en {city}?",
        f"Mejores opciones de {category} en {city}",
        f"Busco {category} en {city} con buenas opiniones, ¿cuáles hay?",
    ]


def prepare_geo(args: Args, s: Session) -> Args:
    """Preguntas estándar (no inventadas por la IA) y datos guardados del negocio."""
    category = s.category or args.get("brand_name", "")
    return {
        **args,
        "brand_name": s.business or args.get("brand_name"),
        "prompts": geo_prompts(category, s.city or ""),
        "website": s.website or args.get("website"),
        "repetitions": get_settings().whatsapp_geo_repetitions,
        "include_website_audit": bool(s.website or args.get("website")),
        "engines": None,
    }


def _geo_rivals(summary: Data, n: int = 5) -> list[tuple[str, int]]:
    rivals = {
        **summary.get("competitor_appearances", {}),
        **summary.get("discovered_competitors", {}),
    }
    return [(k, c) for k, c in sorted(rivals.items(), key=lambda kv: kv[1], reverse=True) if c][:n]


def digest_geo(data: Data) -> str:
    summary = data.get("summary") or {}
    valid = summary.get("total_responses", 0) - summary.get("failed_responses", 0)
    if not valid:
        return "Sin datos: las IA no respondieron esta vez."
    lines = [
        f"Se hicieron {valid} preguntas a asistentes de IA (ChatGPT, Gemini…) como lo haría un "
        f"cliente. El negocio apareció en el {summary.get('appearance_rate', 0):.0f} % de las "
        "respuestas"
        + (
            f", en promedio en el puesto {summary['avg_position']}."
            if summary.get("avg_position")
            else "."
        )
    ]
    if rivals := _geo_rivals(summary):
        lines.append(
            "Negocios que las IA recomiendan: " + ", ".join(f"{n} ({c})" for n, c in rivals) + "."
        )
    if audit := data.get("audit"):
        lines.append(digest_audit(audit))
    insights = data.get("insights") or {}
    if insights.get("overall"):
        lines.append("Diagnóstico: " + _clip(insights["overall"], 500))
    if recs := insights.get("recommendations"):
        lines.append(
            "Recomendaciones sugeridas: "
            + "; ".join(f"{r.get('title')} ({r.get('priority')})" for r in recs[:4])
            + "."
        )
    return "\n".join(lines)


def format_geo(data: Data) -> list[str]:
    summary = data.get("summary") or {}
    brand = (data.get("brand") or {}).get("name", "tu negocio")
    valid = summary.get("total_responses", 0) - summary.get("failed_responses", 0)
    if not valid:
        return ["No pude obtener respuestas de las IA esta vez. Prueba de nuevo en un rato."]

    rate = summary.get("appearance_rate", 0)
    lines = [
        f"*¿Te recomiendan las IA? — {brand}*",
        "",
        f"Hice *{valid} preguntas* a asistentes de IA con búsqueda en internet, como un cliente.",
        f"Apareciste en el *{rate:.0f} %* de las respuestas"
        + (
            f", en promedio en el *puesto {summary['avg_position']}*."
            if summary.get("avg_position")
            else "."
        ),
    ]
    if top := _geo_rivals(summary):
        lines += ["", "*Quién aparece en tu lugar:*", *[f"• {n} ({c})" for n, c in top]]
    if audit := data.get("audit"):
        lines += ["", f"*Tu web:* {audit.get('score', 0)}/100 para las IA."]
    messages = ["\n".join(lines)]

    insights = data.get("insights") or {}
    recs = insights.get("recommendations") or []
    if insights.get("overall"):
        messages.append(f"*Por qué pasa esto*\n\n{insights['overall']}")
    if recs:
        rec_lines = ["*Qué hacer ahora*"]
        for i, r in enumerate(recs, start=1):
            rec_lines += [
                "",
                f"{i}. {PRIORITY.get(r.get('priority'), '')} *{r.get('title')}*",
                r.get("description", ""),
            ]
            if r.get("draft"):
                rec_lines += ["_Texto sugerido:_", _clip(r["draft"], 600)]
        messages.append("\n".join(rec_lines))
    return messages


# ---------- GEO: revisión técnica de la web ----------


def prepare_audit(args: Args, s: Session) -> Args:
    return {**args, "website": args.get("website") or s.website}


def digest_audit(data: Data) -> str:
    issues = [c.get("label") for c in data.get("checks", []) if c.get("status") != "ok"]
    text = f"Web del negocio: {data.get('score', 0)}/100 en preparación para buscadores e IA."
    return text + (f" Falta: {', '.join(issues[:5])}." if issues else "")


def format_audit(data: Data) -> list[str]:
    checks = data.get("checks", [])
    ok = sum(1 for c in checks if c.get("status") == "ok")
    issues = [c for c in checks if c.get("status") != "ok"]
    lines = [
        f"*Revisión de tu web para las IA: {data.get('score', 0)}/100*",
        data.get("url", ""),
        "",
        f"✅ {ok} puntos bien.",
    ]
    if issues:
        lines += ["", "*Para mejorar:*"]
        lines += [f"{STATUS[c['status']]} *{c['label']}*: {c['detail']}" for c in issues]
    return ["\n".join(lines)]


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


_ONLY_IF_ASKED = (
    "Úsala por separado SOLO si, después del diagnóstico, el cliente pide el detalle de "
    "{what}. Para todo lo demás usa diagnostico_marketing."
)

TOOL_CONFIGS: dict[str, ToolConfig] = {
    "gmaps_analyze_competitors": ToolConfig(
        label="Google Maps",
        rule=f"{_ONLY_IF_ASKED.format(what='su competencia en Google Maps')} {GMAPS_CHOICE_RULE}",
        working="Revisando a tu competencia en Google Maps 📍. Tarda unos minutos; te escribo al terminar.",
        prepare=prepare_gmaps,
        digest=digest_gmaps,
        format_result=format_gmaps,
        needs_user=gmaps_needs_user,
        notice=gmaps_match_notice,
    ),
    "instagram_scrape_top_competitors": ToolConfig(
        label="Instagram",
        rule=_ONLY_IF_ASKED.format(what="su competencia en Instagram"),
        working="Buscando a tu competencia en Instagram 📸. Puede tardar unos minutos; te escribo al terminar.",
        prepare=prepare_instagram,
        digest=digest_instagram,
        format_result=format_instagram,
    ),
    "geo_analyze_brand": ToolConfig(
        label="las IA (ChatGPT, Gemini…)",
        rule=_ONLY_IF_ASKED.format(what="si las IA lo recomiendan"),
        working="Estoy preguntando a las IA como lo haría un cliente 🔎. Tarda unos minutos; te escribo con el resultado.",
        prepare=prepare_geo,
        digest=digest_geo,
        format_result=format_geo,
    ),
    "geo_audit_website": ToolConfig(
        label="tu página web",
        rule=(
            "Úsala solo si el cliente tiene página web y pide revisarla. Es gratis y rápida. "
            "website = la web guardada del negocio."
        ),
        working="Revisando tu web 🌐… te aviso en un momento.",
        prepare=prepare_audit,
        digest=digest_audit,
        format_result=format_audit,
    ),
}

DEFAULT_RULE = "Úsala solo si el cliente lo pide explícitamente."


# ---------- Diagnóstico completo: Maps → Instagram → IA → un consejo simple ----------

DIAGNOSIS_TOOL = "diagnostico_marketing"
PIPELINE: tuple[str, ...] = (
    "gmaps_analyze_competitors",
    "instagram_scrape_top_competitors",
    "geo_analyze_brand",
)
REQUIRED_PROFILE = {"business": "nombre del negocio", "category": "rubro", "city": "ciudad"}

DIAGNOSIS_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": DIAGNOSIS_TOOL,
        "description": (
            "Diagnóstico de marketing completo: revisa la competencia en Google Maps, luego en "
            "Instagram y luego si las IA recomiendan el negocio, y envía al cliente un consejo "
            "simple con qué mejorar. Usa los datos guardados del negocio; no lleva argumentos."
        ),
        "parameters": {"type": "object", "properties": {}},
    },
}
DIAGNOSIS_RULE = (
    "Es la herramienta principal. Úsala cuando tengas nombre del negocio, rubro y ciudad y el "
    "cliente haya pedido o aceptado el diagnóstico (antes avísale que tarda unos minutos)."
)
DIAGNOSIS_WORKING = (
    "¡Vamos! 🚀 Voy a revisar tu negocio en 3 pasos:\n"
    "1. Tu competencia en Google Maps 📍\n"
    "2. Tu competencia en Instagram 📸\n"
    "3. Si las IA te recomiendan 🤖\n\n"
    "Tarda unos minutos. Al final te mando un consejo simple para mejorar tu marketing."
)

ADVICE_PROMPT = """Eres un asesor de marketing para dueños de pequeños negocios que no saben de marketing ni de tecnología.
Con los datos del diagnóstico escribe UN mensaje de WhatsApp para el dueño:

1. Empieza con 1 o 2 frases de cómo está hoy su negocio comparado con la competencia, con 1 o 2 cifras fáciles de entender.
2. Luego "*3 cosas para hacer esta semana:*", numeradas y ordenadas por impacto. Cada una en 1 o 2 frases, concreta, gratis o barata, que el dueño pueda hacer solo (ej.: "Pide a 5 clientes contentos que te dejen una reseña en Google").
3. Cierra con una pregunta corta ofreciendo ayuda concreta (ej.: "¿Te escribo una publicación para Instagram?" o "¿Te escribo el mensaje para pedir reseñas?").

Reglas:
- Palabras simples, como si le hablaras a un vecino. Prohibido usar tecnicismos o siglas (SEO, GEO, engagement, algoritmo, schema, KPI, CTA…). Si necesitas un concepto, explícalo con palabras de todos los días.
- Máximo 15 líneas. Formato WhatsApp: *negrita*; sin títulos con #, sin tablas, sin enlaces.
- Usa solo los datos entregados: no inventes cifras ni nombres. Si una fuente no tiene datos, no la menciones.
- Háblale de "tú"."""


# ---------- Publicación para Instagram (texto listo para copiar) ----------

POST_TOOL = "escribir_publicacion"
POST_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": POST_TOOL,
        "description": (
            "Escribe una publicación de Instagram lista para copiar (texto + hashtags) para el "
            "negocio, usando sus datos y lo aprendido en el diagnóstico."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "tema": {
                    "type": "string",
                    "description": (
                        "Qué quiere comunicar el cliente (ej. 'vacunación de mascotas', "
                        "'nuevo horario'). Vacío si no lo dijo."
                    ),
                },
                "ajustes": {
                    "type": "string",
                    "description": "Cambios pedidos sobre la publicación anterior (ej. 'más corta').",
                },
            },
        },
    },
}
POST_RULE = (
    "Úsala cuando el cliente pida o acepte una publicación o post para Instagram, o pida "
    "cambios a la última que le escribiste (ponlos en 'ajustes'). Necesita nombre y rubro."
)
POST_INTRO = "Aquí tienes una publicación lista para Instagram ✍️ Cópiala tal cual:"
POST_OUTRO = (
    "¿Te la ajusto? Puedo hacerla más corta, cambiar el tono o enfocarla en otro tema. "
    "Súbela con una foto real de tu negocio: funcionan mucho mejor que las de internet 📸"
)
POST_PROMPT = """Eres community manager de pequeños negocios de Chile y Latinoamérica.
Escribe UNA publicación de Instagram para el negocio descrito abajo.

Formato:
- Primera línea: una frase gancho corta que haga detenerse a quien hace scroll.
- 2 a 4 líneas cortas con el mensaje, en lenguaje cercano y simple.
- Un llamado a la acción claro (ej.: "Escríbenos por WhatsApp", "Te esperamos en <ciudad>").
- 1 a 3 emojis en total, bien puestos.
- Al final, 5 a 8 hashtags: del rubro, de la ciudad y del barrio si se conoce.

Reglas:
- Si hay datos del diagnóstico, úsalos para elegir el enfoque (ej. lo que le funciona a la competencia), pero no menciones a la competencia ni cifras del diagnóstico.
- No inventes precios, promociones, direcciones, horarios ni teléfonos.
- Devuelve SOLO el texto de la publicación, sin comillas ni explicaciones."""
