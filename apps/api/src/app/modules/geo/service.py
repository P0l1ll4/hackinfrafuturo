"""Lógica de negocio de GEO. No conoce HTTP; solo habla con el store."""

from collections import Counter

from app.modules.geo.detector import merge_names, normalize
from app.modules.geo.schemas import (
    Audit,
    Brand,
    BrandCreate,
    BrandUpdate,
    EngineResponse,
    EngineSummary,
    HistoryPoint,
    Insight,
    InsightDetail,
    Mention,
    Prompt,
    PromptCreate,
    PromptSummary,
    Recommendation,
    ResponseDetail,
    Round,
    RoundDetail,
    RoundStatus,
    RoundSummary,
    Source,
    now,
)
from app.modules.geo.store import JsonStore


class NoPromptsError(Exception):
    """La marca no tiene preguntas: no hay nada que ejecutar."""


class QuotaError(Exception):
    """La ronda pediría más consultas de las permitidas."""


def _dump(model: Brand | Prompt | Round | EngineResponse | Mention) -> dict[str, object]:
    return model.model_dump(mode="json")


# ---------- Marcas ----------


async def create_brand(store: JsonStore, data: BrandCreate) -> Brand:
    brand = Brand(**data.model_dump())
    await store.insert("brands", _dump(brand))
    return brand


async def list_brands(store: JsonStore) -> list[Brand]:
    return [Brand(**r) for r in await store.list("brands")]


async def get_brand(store: JsonStore, brand_id: str) -> Brand | None:
    record = await store.get("brands", brand_id)
    return Brand(**record) if record else None


async def update_brand(store: JsonStore, brand_id: str, data: BrandUpdate) -> Brand:
    changes = data.model_dump(exclude_unset=True)
    return Brand(**await store.update("brands", brand_id, **changes))


async def delete_brand(store: JsonStore, brand_id: str) -> None:
    """Borra la marca y todo lo que depende de ella."""
    round_ids = {r["id"] for r in await store.list("rounds", brand_id=brand_id)}
    response_ids = {
        r["id"] for r in await store.list("responses", where=lambda r: r["round_id"] in round_ids)
    }
    await store.delete_where("mentions", where=lambda m: m["response_id"] in response_ids)
    for collection in ("responses", "insights", "recommendations", "sources"):
        await store.delete_where(collection, where=lambda r: r["round_id"] in round_ids)
    await store.delete_where("rounds", brand_id=brand_id)
    await store.delete_where("prompts", brand_id=brand_id)
    await store.delete_where("audits", brand_id=brand_id)
    await store.delete_where("brands", id=brand_id)


# ---------- Preguntas ----------


async def create_prompt(store: JsonStore, brand_id: str, data: PromptCreate) -> Prompt:
    prompt = Prompt(brand_id=brand_id, text=data.text)
    await store.insert("prompts", _dump(prompt))
    return prompt


async def list_prompts(store: JsonStore, brand_id: str) -> list[Prompt]:
    prompts = [Prompt(**r) for r in await store.list("prompts", brand_id=brand_id)]
    return sorted(prompts, key=lambda p: p.created_at)


async def get_prompt(store: JsonStore, prompt_id: str) -> Prompt | None:
    record = await store.get("prompts", prompt_id)
    return Prompt(**record) if record else None


async def update_prompt(store: JsonStore, prompt_id: str, data: PromptCreate) -> Prompt:
    return Prompt(**await store.update("prompts", prompt_id, text=data.text))


async def delete_prompt(store: JsonStore, prompt_id: str) -> None:
    await store.delete_where("prompts", id=prompt_id)


# ---------- Rondas ----------


async def create_round(
    store: JsonStore, brand_id: str, repetitions: int, engines: list[str], max_queries: int
) -> Round:
    prompts = await store.list("prompts", brand_id=brand_id)
    if not prompts:
        raise NoPromptsError("La marca no tiene preguntas registradas")
    planned = len(prompts) * len(engines) * repetitions
    if planned > max_queries:
        raise QuotaError(
            f"La ronda haría {planned} consultas ({len(prompts)} preguntas × {len(engines)} "
            f"motores × {repetitions} repeticiones) y el máximo es {max_queries} "
            "(GEO_MAX_QUERIES_PER_ROUND). Baja las repeticiones o el número de preguntas."
        )
    round_ = Round(
        brand_id=brand_id, repetitions=repetitions, engines=engines, planned_queries=planned
    )
    await store.insert("rounds", _dump(round_))
    return round_


async def get_round(store: JsonStore, round_id: str) -> Round | None:
    record = await store.get("rounds", round_id)
    return Round(**record) if record else None


async def list_rounds(store: JsonStore, brand_id: str) -> list[Round]:
    rounds = [Round(**r) for r in await store.list("rounds", brand_id=brand_id)]
    return sorted(rounds, key=lambda r: r.created_at)


async def fail_interrupted_rounds(store: JsonStore) -> int:
    """Al arrancar: las rondas que quedaron a medias (reinicio) se marcan como fallidas."""
    pending = {RoundStatus.QUEUED, RoundStatus.RUNNING, RoundStatus.ANALYZING}
    stale = await store.list("rounds", where=lambda r: r["status"] in pending)
    for r in stale:
        await store.update(
            "rounds",
            r["id"],
            status=RoundStatus.FAILED,
            error="Interrumpida por un reinicio del servidor",
            finished_at=now().isoformat(),
        )
    return len(stale)


async def list_sources(store: JsonStore, round_id: str) -> list[Source]:
    sources = [Source(**s) for s in await store.list("sources", round_id=round_id)]
    return sorted(sources, key=lambda s: s.times_cited, reverse=True)


async def save_audit(store: JsonStore, audit: Audit) -> Audit:
    await store.insert("audits", audit.model_dump(mode="json"))
    return audit


async def get_latest_audit(store: JsonStore, brand_id: str) -> Audit | None:
    audits = await store.list("audits", brand_id=brand_id)
    return Audit(**max(audits, key=lambda a: a["created_at"])) if audits else None


async def responses_with_mentions(store: JsonStore, round_id: str) -> list[ResponseDetail]:
    responses = await store.list("responses", round_id=round_id)
    ids = {r["id"] for r in responses}
    mentions = await store.list("mentions", where=lambda m: m["response_id"] in ids)

    by_response: dict[str, list[Mention]] = {}
    for m in mentions:
        by_response.setdefault(m["response_id"], []).append(Mention(**m))

    details = [
        ResponseDetail(**r, mentions=sorted(by_response.get(r["id"], []), key=lambda m: m.position))
        for r in responses
    ]
    return sorted(details, key=lambda d: (d.prompt_id, d.engine, d.attempt))


async def get_round_detail(store: JsonStore, round_id: str) -> RoundDetail | None:
    round_ = await get_round(store, round_id)
    if round_ is None:
        return None
    responses = await responses_with_mentions(store, round_id)
    return RoundDetail(**round_.model_dump(), responses=responses)


async def get_round_summary(store: JsonStore, round_id: str) -> RoundSummary | None:
    round_ = await get_round(store, round_id)
    if round_ is None:
        return None
    brand = await get_brand(store, round_.brand_id)
    prompts = {p.id: p for p in await list_prompts(store, round_.brand_id)}
    responses = await responses_with_mentions(store, round_id)

    valid = [r for r in responses if r.error is None]
    own_mentions = [m for r in valid for m in r.mentions if m.is_own]
    own_positions = [m.position for m in own_mentions]

    mention_counts = Counter(m.brand for r in valid for m in r.mentions)
    total_mentions = sum(mention_counts.values())
    discovered = merge_names(
        Counter(
            m.brand
            for r in valid
            for m in {x.brand: x for x in r.mentions if x.discovered}.values()
        )
    )
    own_domain = _site_domain(brand.website) if brand and brand.website else None
    own_site_citations = (
        sum(any(c.domain and own_domain in c.domain for c in r.citations) for r in valid)
        if own_domain
        else 0
    )

    by_prompt = []
    for prompt_id, prompt in prompts.items():
        prompt_valid = [r for r in valid if r.prompt_id == prompt_id]
        hits = sum(any(m.is_own for m in r.mentions) for r in prompt_valid)
        by_prompt.append(
            PromptSummary(
                prompt_id=prompt_id,
                text=prompt.text,
                responses=len(prompt_valid),
                appearances=hits,
                appearance_rate=_pct(hits, len(prompt_valid)),
            )
        )

    by_engine = []
    for engine in round_.engines:
        engine_all = [r for r in responses if r.engine == engine]
        engine_valid = [r for r in engine_all if r.error is None]
        positions = [m.position for r in engine_valid for m in r.mentions if m.is_own]
        by_engine.append(
            EngineSummary(
                engine=engine,
                responses=len(engine_all),
                failed_responses=len(engine_all) - len(engine_valid),
                appearances=len(positions),
                appearance_rate=_pct(len(positions), len(engine_valid)),
                avg_position=round(sum(positions) / len(positions), 2) if positions else None,
            )
        )

    # Cada dominio cuenta una vez por respuesta
    domains = Counter(d for r in valid for d in {c.domain for c in r.citations if c.domain})

    return RoundSummary(
        round_id=round_.id,
        brand=brand.name if brand else round_.brand_id,
        status=round_.status,
        total_responses=len(responses),
        failed_responses=len(responses) - len(valid),
        appearances=len(own_positions),
        appearance_rate=_pct(len(own_positions), len(valid)),
        avg_position=round(sum(own_positions) / len(own_positions), 2) if own_positions else None,
        share_of_voice={b: _pct(n, total_mentions) for b, n in mention_counts.most_common()},
        competitor_appearances={
            c: mention_counts.get(c, 0) for c in (brand.competitors if brand else [])
        },
        own_sentiment=dict(Counter(m.sentiment for m in own_mentions if m.sentiment)),
        by_engine=by_engine,
        by_prompt=by_prompt,
        discovered_competitors=discovered,
        top_domains=dict(domains.most_common(15)),
        own_site_citations=own_site_citations,
    )


async def get_history(store: JsonStore, brand_id: str) -> list[HistoryPoint]:
    """Evolución de la visibilidad de la marca ronda a ronda."""
    points = []
    for round_ in await list_rounds(store, brand_id):
        if round_.status != RoundStatus.COMPLETED:
            continue
        summary = await get_round_summary(store, round_.id)
        if summary is None:
            continue
        points.append(
            HistoryPoint(
                round_id=round_.id,
                created_at=round_.created_at,
                status=round_.status,
                appearance_rate=summary.appearance_rate,
                avg_position=summary.avg_position,
                share_of_voice=summary.share_of_voice.get(summary.brand, 0.0),
                by_engine={e.engine: e.appearance_rate for e in summary.by_engine},
            )
        )
    return points


async def get_latest_insight(store: JsonStore, round_id: str) -> InsightDetail | None:
    """Último diagnóstico de la ronda con sus recomendaciones (alta → baja prioridad)."""
    insights = await store.list("insights", round_id=round_id)
    if not insights:
        return None
    latest = Insight(**max(insights, key=lambda i: i["created_at"]))
    order = {"alta": 0, "media": 1, "baja": 2}
    recommendations = sorted(
        (Recommendation(**r) for r in await store.list("recommendations", insight_id=latest.id)),
        key=lambda r: order[r.priority],
    )
    return InsightDetail(**latest.model_dump(), recommendations=recommendations)


def _site_domain(website: str) -> str:
    host = website.split("//")[-1].split("/")[0]
    return normalize(host).removeprefix("www.")


def _pct(part: int, total: int) -> float:
    return round(100 * part / total, 1) if total else 0.0
