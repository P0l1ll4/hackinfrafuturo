"""Auditoría técnica GEO de la web de una marca (determinista, sin IA ni coste).

Revisa si los asistentes de IA y sus buscadores pueden leer y entender el sitio.
"""

import asyncio
from urllib.parse import urljoin, urlparse
from urllib.robotparser import RobotFileParser

from app.modules.geo.schemas import Audit, AuditCheck
from app.modules.geo.web import FetchError, Page, fetch, parse_html

# Rastreadores de los principales asistentes y buscadores de IA.
AI_CRAWLERS = {
    "GPTBot": "OpenAI (entrenamiento)",
    "OAI-SearchBot": "ChatGPT búsqueda",
    "ChatGPT-User": "ChatGPT navegando",
    "PerplexityBot": "Perplexity",
    "ClaudeBot": "Anthropic Claude",
    "Google-Extended": "Gemini",
    "Googlebot": "Google (AI Overviews)",
    "Bingbot": "Bing / Copilot",
}

LOCAL_TYPES = {"LocalBusiness", "VeterinaryCare", "Store", "Restaurant", "MedicalBusiness"}
ORG_TYPES = {"Organization", "Corporation", *LOCAL_TYPES}

WEIGHTS = {"ok": 1.0, "warn": 0.5, "fail": 0.0}


async def run_audit(brand_id: str, website: str) -> Audit:
    url = website if website.startswith(("http://", "https://")) else f"https://{website}"
    checks: list[AuditCheck] = []

    try:
        page = await fetch(url)
    except (FetchError, Exception) as exc:  # sin portada no hay nada más que revisar
        checks.append(_check("reachable", "La web responde", "fail", f"No se pudo abrir: {exc}"))
        return Audit(brand_id=brand_id, url=url, score=0, checks=checks)

    checks.append(
        _check(
            "reachable",
            "La web responde",
            "ok" if page.status == 200 else "fail",
            f"HTTP {page.status} en {page.url}",
        )
    )
    checks.append(
        _check(
            "https",
            "Usa HTTPS",
            "ok" if page.url.startswith("https://") else "fail",
            "Conexión segura" if page.url.startswith("https://") else "La web no usa HTTPS",
        )
    )
    checks += _content_checks(page)

    base = f"{urlparse(page.url).scheme}://{urlparse(page.url).netloc}"
    robots, llms, sitemap = await asyncio.gather(
        _get(urljoin(base, "/robots.txt")),
        _get(urljoin(base, "/llms.txt")),
        _get(urljoin(base, "/sitemap.xml")),
    )
    checks += _robots_checks(base, robots)
    checks.append(
        _check(
            "llms_txt",
            "Archivo llms.txt",
            "ok" if llms and llms.status == 200 else "warn",
            "Existe /llms.txt"
            if llms and llms.status == 200
            else "No hay /llms.txt (resumen del sitio pensado para IA; recomendable, no obligatorio)",
        )
    )
    in_robots = bool(robots and robots.status == 200 and "sitemap:" in robots.html.lower())
    has_sitemap = bool(sitemap and sitemap.status == 200) or in_robots
    checks.append(
        _check(
            "sitemap",
            "Sitemap",
            "ok" if has_sitemap else "warn",
            "Sitemap disponible" if has_sitemap else "No se encontró sitemap.xml",
        )
    )

    score = round(100 * sum(WEIGHTS[c.status] for c in checks) / len(checks))
    return Audit(brand_id=brand_id, url=page.url, score=score, checks=checks)


def _content_checks(page: Page) -> list[AuditCheck]:
    parsed = parse_html(page.html)
    description = parsed.meta.get("description", "")
    types = set(parsed.schema_types)
    words = len(parsed.text.split())

    return [
        _check(
            "title",
            "Título de la página",
            "ok" if 10 <= len(parsed.title) <= 70 else ("warn" if parsed.title else "fail"),
            f"«{parsed.title}» ({len(parsed.title)} caracteres)" if parsed.title else "Sin <title>",
        ),
        _check(
            "meta_description",
            "Meta descripción",
            "ok" if 50 <= len(description) <= 170 else ("warn" if description else "fail"),
            f"{len(description)} caracteres" if description else "Sin meta description",
        ),
        _check(
            "h1",
            "Encabezado principal (H1)",
            "ok" if len(parsed.h1) == 1 else "warn",
            f"{len(parsed.h1)} H1 encontrados" + (f": «{parsed.h1[0]}»" if parsed.h1 else ""),
        ),
        _check(
            "schema",
            "Datos estructurados (schema.org)",
            "ok" if types else "fail",
            f"Tipos: {', '.join(sorted(types))}" if types else "Sin JSON-LD de schema.org",
        ),
        _check(
            "schema_org",
            "Ficha de organización o negocio local",
            "ok" if types & ORG_TYPES else "fail",
            "Presente" if types & ORG_TYPES else "Falta Organization o LocalBusiness en schema.org",
        ),
        _check(
            "schema_faq",
            "Preguntas frecuentes (FAQPage)",
            "ok" if "FAQPage" in types else "warn",
            "Presente"
            if "FAQPage" in types
            else "Sin FAQPage: las IA citan mucho las respuestas directas",
        ),
        _check(
            "content",
            "Cantidad de texto en la portada",
            "ok" if words >= 300 else ("warn" if words >= 100 else "fail"),
            f"{words} palabras"
            + ("" if words >= 300 else " (poco contenido que las IA puedan citar)"),
        ),
    ]


def _robots_checks(base: str, robots: Page | None) -> list[AuditCheck]:
    if robots is None or robots.status != 200:
        return [
            _check(
                "robots",
                "Acceso de rastreadores de IA",
                "ok",
                "Sin robots.txt: todos los rastreadores pueden entrar",
            )
        ]
    parser = RobotFileParser()
    parser.parse(robots.html.splitlines())
    blocked = [
        f"{bot} ({who})"
        for bot, who in AI_CRAWLERS.items()
        if not parser.can_fetch(bot, base + "/")
    ]
    return [
        _check(
            "robots",
            "Acceso de rastreadores de IA",
            "fail" if blocked else "ok",
            "Bloqueados en robots.txt: " + ", ".join(blocked)
            if blocked
            else "robots.txt permite a todos los rastreadores de IA",
        )
    ]


async def _get(url: str) -> Page | None:
    try:
        return await fetch(url)
    except Exception:
        return None


def _check(key: str, label: str, status: str, detail: str) -> AuditCheck:
    return AuditCheck(key=key, label=label, status=status, detail=detail)  # type: ignore[arg-type]
