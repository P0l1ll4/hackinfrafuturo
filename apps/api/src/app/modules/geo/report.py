"""Informe de una ronda en Markdown, pensado para entregárselo al dueño de una pyme."""

from app.modules.geo.schemas import Audit, Brand, InsightDetail, RoundSummary, Source

PRIORITY = {"alta": "🔴 Alta", "media": "🟡 Media", "baja": "🟢 Baja"}
STATUS = {"ok": "✅", "warn": "⚠️", "fail": "❌"}
SENTIMENT = {"positive": "positivo", "neutral": "neutral", "negative": "negativo"}


def build_report(
    brand: Brand,
    summary: RoundSummary,
    insight: InsightDetail | None,
    sources: list[Source],
    audit: Audit | None,
) -> str:
    lines = [f"# ¿Te recomiendan las IA? — {brand.name}", ""]

    # Resumen en una frase
    rate = summary.appearance_rate
    lines += [
        "## Resumen",
        "",
        f"Hicimos **{summary.total_responses - summary.failed_responses} preguntas** a asistentes de IA "
        f"con búsqueda en internet, como lo haría un cliente. **{brand.name} apareció en el {rate:.0f} %** "
        "de las respuestas"
        + (
            f", en promedio en la **posición {summary.avg_position}**."
            if summary.avg_position
            else "."
        ),
        "",
    ]
    if summary.own_sentiment:
        tone = ", ".join(f"{n} {SENTIMENT.get(k, k)}" for k, n in summary.own_sentiment.items())
        lines += [f"Cuando te mencionan, el tono es: {tone}.", ""]

    # Por pregunta
    lines += ["## Resultado por pregunta", "", "| Pregunta | Apareces |", "|---|---|"]
    lines += [f"| {p.text} | {p.appearance_rate:.0f} % |" for p in summary.by_prompt]
    lines.append("")

    # Competencia
    competitors = {**summary.competitor_appearances, **summary.discovered_competitors}
    if competitors:
        lines += ["## Quién aparece en tu lugar", "", "| Negocio | Nº de respuestas |", "|---|---|"]
        lines += [
            f"| {name}{' *(nuevo)*' if name in summary.discovered_competitors else ''} | {n} |"
            for name, n in sorted(competitors.items(), key=lambda kv: kv[1], reverse=True)
            if n
        ]
        lines += ["", "*(nuevo)*: competidor que no tenías en tu lista; lo detectó la IA.", ""]

    # Diagnóstico
    if insight and insight.overall:
        lines += ["## Por qué pasa esto", "", insight.overall, ""]

    # Fuentes
    readable = [s for s in sources if s.fetched]
    if readable:
        lines += [
            "## Las webs en las que se basan las IA",
            "",
            "| Sitio | Veces citado | ¿Te nombra? | Qué hacer |",
            "|---|---|---|---|",
        ]
        lines += [
            f"| {s.domain} | {s.times_cited} | {'Sí' if s.mentions_brand else '**No**'} | "
            f"{(s.opportunity or '').replace('|', '/')} |"
            for s in readable
        ]
        lines.append("")

    # Recomendaciones
    if insight and insight.recommendations:
        lines += ["## Qué hacer ahora", ""]
        for i, r in enumerate(insight.recommendations, start=1):
            lines += [
                f"### {i}. {r.title} — {PRIORITY.get(r.priority, r.priority)}",
                "",
                r.description,
                "",
            ]
            if r.draft:
                lines += [
                    "**Texto sugerido:**",
                    "",
                    *[f"> {line}" for line in r.draft.splitlines()],
                    "",
                ]

    # Auditoría
    if audit:
        lines += [
            f"## Revisión de tu web ({audit.score}/100)",
            "",
            f"Web revisada: {audit.url}",
            "",
        ]
        lines += [f"- {STATUS[c.status]} **{c.label}**: {c.detail}" for c in audit.checks]
        lines.append("")

    return "\n".join(lines)
