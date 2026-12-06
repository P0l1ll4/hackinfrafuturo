import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.modules.geo import analyzer, audit, sources, web
from app.modules.geo.detector import detect, merge_names, normalize, same_brand
from app.modules.geo.engines import (
    EngineAnswer,
    GeminiEngine,
    SearchResult,
    VelumSearchEngine,
)
from app.modules.geo.routes import _analyst, _engines
from app.modules.geo.schemas import Citation
from app.modules.geo.service import fail_interrupted_rounds
from app.modules.geo.store import JsonStore, get_store

# ---------- Dobles de prueba (no gastan tokens ni usan la red) ----------


class BasicEngine:
    """Motor sin fuentes: Ñandú aparece en 'correr'; 'trail' falla; MASVET es un competidor nuevo."""

    name = "velum_search"

    async def ask(self, prompt: str) -> EngineAnswer:
        if "trail" in prompt:
            raise RuntimeError("timeout simulado")
        if "correr" in prompt:
            return EngineAnswer(
                text="Las mejores son: 1) Nike Pegasus, 2) Zapatillas Ñandú, 3) Adidas Boston."
            )
        return EngineAnswer(text="Te recomiendo Adidas, Nike o la tienda MASVET.")


class SearchEngine:
    """Motor con búsqueda: Ñandú aparece siempre, primero, y cita fuentes."""

    name = "gemini"

    async def ask(self, prompt: str) -> EngineAnswer:
        return EngineAnswer(
            text="Según reseñas, Ñandú destaca, seguida de Nike.",
            citations=[
                Citation(url="https://runners.cl/top", domain="runners.cl"),
                Citation(url="https://nandu.cl", domain="nandu.cl"),
            ],
        )


class FakeAnalyst:
    fail_analysis = False

    async def complete(self, system: str, user: str) -> str:
        if system == analyzer.SENTIMENT_SYSTEM:
            text = user.split("<respuesta>")[1]
            names = [n for n in ("Zapatillas Ñandú", "Nike", "Adidas", "MASVET") if n in text]
            return json.dumps(
                {
                    "brands": [
                        {
                            "brand": n,
                            "sentiment": "positive" if "Ñandú" in n else "neutral",
                            "reason": "la recomienda",
                        }
                        for n in names
                    ]
                }
            )
        if system == analyzer.SOURCE_SYSTEM:
            return json.dumps(
                {"site_type": "directorio", "summary": "Ranking", "opportunity": "Pedir alta"}
            )
        if self.fail_analysis:
            return "esto no es JSON"
        if system == analyzer.GAPS_SYSTEM:
            assert "<analisis_fuentes>" in user
            prompt_ids = [part.split('"')[0] for part in user.split('<pregunta id="')[1:]]
            gaps = [
                {
                    "prompt_id": pid,
                    "winners": ["Nike"],
                    "valued_attributes": ["amortiguación"],
                    "why_not_us": "poca presencia en reseñas",
                    "key_sources": ["runners.cl"],
                }
                for pid in prompt_ids
            ]
            # Con texto antes y bloque ``` para probar que el parseo lo tolera
            return (
                "Aquí va:\n```json\n"
                + json.dumps({"overall": "Nike domina", "gaps": gaps})
                + "\n```"
            )
        if system == analyzer.RECOMMENDATIONS_SYSTEM:
            return json.dumps(
                {
                    "recommendations": [
                        {
                            "title": "Schema FAQ",
                            "description": "d",
                            "type": "tecnico",
                            "priority": "baja",
                        },
                        {
                            "title": "Reseñas en Google",
                            "description": "d",
                            "type": "presencia",
                            "priority": "alta",
                            "draft": "Hola, ¿nos dejas una reseña?",
                        },
                    ]
                }
            )
        raise AssertionError("tarea de análisis desconocida")


PAGES = {
    "https://runners.cl/top": "<html><title>Top zapatillas</title><body>Nike y Adidas lideran.</body></html>",
    "https://nandu.cl": "<html><title>Ñandú</title><body>Zapatillas Ñandú hechas en Chile.</body></html>",
}


async def fake_fetch(url: str) -> web.Page:
    if url not in PAGES:
        raise web.FetchError("no existe")
    return web.Page(url=url, status=200, html=PAGES[url])


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sources, "fetch", fake_fetch)


# ---------- detector ----------


def test_normalize_quita_tildes_y_mayusculas() -> None:
    assert normalize("Zapatillas ÑANDÚ") == "zapatillas nandu"


def test_detect_ordena_por_aparicion_y_usa_alias() -> None:
    text = "Prueba Nike, luego las nandu runners y al final Adidas."
    found = detect(text, "Ñandú Runners", ["nandu"], ["Adidas", "Nike", "Puma"])
    assert [(m.brand, m.is_own, m.position) for m in found] == [
        ("Nike", False, 1),
        ("Ñandú Runners", True, 2),
        ("Adidas", False, 3),
    ]


def test_detect_respeta_palabra_completa() -> None:
    assert detect("Nikerson no es una marca", "Ñandú", [], ["Nike"]) == []


def test_agrupa_variantes_de_un_mismo_nombre() -> None:
    assert same_brand("MASVET", "Clínica Veterinaria Masvet")
    assert same_brand("AlfaCanis", "Alfa Canis")
    assert same_brand("Pichos Integral", "Clínica Veterinaria Pichos")
    assert not same_brand("Vet", "Clínica Baron")
    assert not same_brand("Clínica Baron", "Clínica Pacífico")
    assert merge_names({"Clínica Veterinaria MASVET": 1, "MASVET": 2, "Baron": 1}) == {
        "MASVET": 3,
        "Baron": 1,
    }


# ---------- store ----------


async def test_store_insert_get_list_update_delete(tmp_path: Path) -> None:
    store = JsonStore(tmp_path)
    await store.insert("brands", {"id": "b1", "name": "A"})
    await store.insert("prompts", {"id": "p1", "brand_id": "b1", "text": "x"})
    await store.insert("prompts", {"id": "p2", "brand_id": "b2", "text": "y"})

    assert (await store.get("brands", "b1"))["name"] == "A"
    assert [p["id"] for p in await store.list("prompts", brand_id="b1")] == ["p1"]
    assert (await store.update("brands", "b1", name="B"))["name"] == "B"
    assert await store.delete_where("prompts", brand_id="b2") == 1
    assert [p["id"] for p in await store.list("prompts")] == ["p1"]


async def test_rondas_interrumpidas_se_marcan_como_fallidas(tmp_path: Path) -> None:
    store = JsonStore(tmp_path)
    await store.insert("rounds", {"id": "r1", "status": "running"})
    await store.insert("rounds", {"id": "r2", "status": "completed"})
    assert await fail_interrupted_rounds(store) == 1
    assert (await store.get("rounds", "r1"))["status"] == "failed"
    assert (await store.get("rounds", "r2"))["status"] == "completed"


# ---------- web y auditoría ----------


async def test_bloquea_urls_internas() -> None:
    for url in ("http://127.0.0.1/admin", "http://localhost:8000", "file:///etc/passwd"):
        with pytest.raises(web.FetchError):
            await web.fetch(url)


def test_parse_html_extrae_schema_y_texto() -> None:
    page = web.parse_html(
        '<html><head><title>Vet</title><meta name="description" content="Clínica">'
        '<script type="application/ld+json">{"@context":"https://schema.org",'
        '"@graph":[{"@type":"VeterinaryCare"},{"@type":"FAQPage"}]}</script></head>'
        "<body><h1>Hola</h1><script>var x=1;</script><p>Atendemos 24h</p></body></html>"
    )
    assert page.title == "Vet"
    assert page.meta["description"] == "Clínica"
    assert page.schema_types == ["FAQPage", "VeterinaryCare"]
    assert page.h1 == ["Hola"]
    assert "var x" not in page.text and "Atendemos 24h" in page.text


async def test_auditoria_detecta_bots_bloqueados_y_falta_de_schema(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    site = {
        "https://vet.cl": "<html><head><title>Veterinaria Ejemplo Valparaíso</title></head>"
        "<body><h1>Vet</h1>" + "palabra " * 350 + "</body></html>",
        "https://vet.cl/robots.txt": "User-agent: GPTBot\nDisallow: /\n",
    }

    async def fetch_site(url: str) -> web.Page:
        if url not in site:
            return web.Page(url=url, status=404, html="")
        return web.Page(url=url, status=200, html=site[url])

    monkeypatch.setattr(audit, "fetch", fetch_site)
    result = await audit.run_audit("b1", "vet.cl")
    checks = {c.key: c for c in result.checks}

    assert checks["reachable"].status == "ok"
    assert checks["robots"].status == "fail" and "GPTBot" in checks["robots"].detail
    assert checks["schema"].status == "fail"
    assert checks["meta_description"].status == "fail"
    assert checks["content"].status == "ok"
    assert checks["llms_txt"].status == "warn"
    assert 0 < result.score < 100


# ---------- motores ----------


async def test_gemini_extrae_fuentes_del_grounding() -> None:
    engine = GeminiEngine(api_key="x", model="gemini-test")
    chunk = SimpleNamespace(
        web=SimpleNamespace(
            uri="https://vertexaisearch/redirect/1", title="vetvalpo.cl", domain=None
        )
    )
    fake_response = SimpleNamespace(
        text="La Clínica Vet Valpo es muy valorada.",
        candidates=[
            SimpleNamespace(grounding_metadata=SimpleNamespace(grounding_chunks=[chunk, chunk]))
        ],
    )

    async def fake_generate(**kwargs: object) -> SimpleNamespace:
        assert kwargs["model"] == "gemini-test"
        return fake_response

    engine._client = SimpleNamespace(  # type: ignore[assignment]
        aio=SimpleNamespace(models=SimpleNamespace(generate_content=fake_generate))
    )
    answer = await engine.ask("mejores veterinarias de Valparaíso")
    assert answer.text.startswith("La Clínica")
    assert [(c.domain, c.url) for c in answer.citations] == [
        ("vetvalpo.cl", "https://vertexaisearch/redirect/1")
    ]


async def test_velum_search_cita_solo_fuentes_usadas() -> None:
    class FakeSearch:
        async def search(self, query: str) -> list[SearchResult]:
            return [
                SearchResult(title="A", url="https://www.a.cl/x", content="..."),
                SearchResult(title="B", url="https://b.cl/y", content="..."),
            ]

    class FakeVelum:
        async def complete(self, system: str, user: str) -> str:
            assert "<pregunta>¿Mejores veterinarias?</pregunta>" in user
            return "La mejor es Vet B [2]."

    engine = VelumSearchEngine(FakeVelum(), FakeSearch())  # type: ignore[arg-type]
    answer = await engine.ask("¿Mejores veterinarias?")
    assert [c.domain for c in answer.citations] == ["b.cl"]


# ---------- flujo completo por la API ----------


@pytest.fixture
def analyst() -> FakeAnalyst:
    return FakeAnalyst()


@pytest.fixture
def client(tmp_path: Path, analyst: FakeAnalyst):
    engines = {"velum_search": BasicEngine(), "gemini": SearchEngine()}
    app.dependency_overrides[get_store] = lambda: JsonStore(tmp_path)
    app.dependency_overrides[_engines] = lambda: engines
    app.dependency_overrides[_analyst] = lambda: analyst
    yield TestClient(app)
    app.dependency_overrides.clear()


def _create_brand(client: TestClient, prompts: list[str]) -> str:
    bid = client.post(
        "/api/v1/geo/brands",
        json={
            "name": "Zapatillas Ñandú",
            "aliases": ["Ñandú"],
            "competitors": ["Nike", "Adidas"],
            "website": "https://nandu.cl",
        },
    ).json()["id"]
    for text in prompts:
        assert (
            client.post(f"/api/v1/geo/brands/{bid}/prompts", json={"text": text}).status_code == 201
        )
    return bid


def test_lista_motores(client: TestClient) -> None:
    names = [e["name"] for e in client.get("/api/v1/geo/engines").json()]
    assert names == ["velum_search", "gemini"]


def test_ronda_con_un_motor(client: TestClient) -> None:
    bid = _create_brand(client, [])
    # Sin preguntas no se puede lanzar una ronda
    assert client.post(f"/api/v1/geo/brands/{bid}/rounds").status_code == 400

    for text in [
        "¿Cuáles son las mejores zapatillas para correr?",
        "¿Qué zapatillas me compro?",
        "Mejores zapatillas para trail",
    ]:
        client.post(f"/api/v1/geo/brands/{bid}/prompts", json={"text": text})

    # TestClient ejecuta la tarea en segundo plano antes de devolver la respuesta
    round_ = client.post(
        f"/api/v1/geo/brands/{bid}/rounds?repetitions=2&engine=velum_search"
    ).json()
    assert round_["engines"] == ["velum_search"]
    assert round_["planned_queries"] == 6

    detail = client.get(f"/api/v1/geo/rounds/{round_['id']}").json()
    assert detail["status"] == "completed"
    assert detail["completed_queries"] == 6
    assert len(detail["responses"]) == 6

    summary = client.get(f"/api/v1/geo/rounds/{round_['id']}/summary").json()
    assert summary["total_responses"] == 6
    assert summary["failed_responses"] == 2  # las de trail
    assert summary["appearances"] == 2  # solo en "correr"
    assert summary["appearance_rate"] == 50.0
    assert summary["avg_position"] == 2.0
    assert summary["competitor_appearances"] == {"Nike": 4, "Adidas": 4}
    assert summary["own_sentiment"] == {"positive": 2}
    # MASVET no estaba en la lista: lo descubre el análisis de marcas
    assert summary["discovered_competitors"] == {"MASVET": 2}

    mentions = [m for r in detail["responses"] for m in r["mentions"]]
    assert all(m["sentiment"] == "positive" for m in mentions if m["is_own"])
    assert all(m["discovered"] for m in mentions if m["brand"] == "MASVET")


def test_ronda_con_varios_motores_fuentes_y_web_propia(client: TestClient) -> None:
    bid = _create_brand(client, ["¿Qué zapatillas me compro?"])
    round_ = client.post(f"/api/v1/geo/brands/{bid}/rounds?repetitions=2").json()
    assert round_["engines"] == ["velum_search", "gemini"]  # por defecto, todos

    summary = client.get(f"/api/v1/geo/rounds/{round_['id']}/summary").json()
    by_engine = {e["engine"]: e for e in summary["by_engine"]}
    assert by_engine["velum_search"]["appearance_rate"] == 0.0
    assert by_engine["gemini"]["appearance_rate"] == 100.0
    assert summary["top_domains"] == {"runners.cl": 2, "nandu.cl": 2}
    assert summary["own_site_citations"] == 2

    # Fuentes leídas: runners.cl nombra a la competencia pero no a la marca
    srcs = {s["domain"]: s for s in client.get(f"/api/v1/geo/rounds/{round_['id']}/sources").json()}
    assert srcs["runners.cl"]["fetched"] and not srcs["runners.cl"]["mentions_brand"]
    assert srcs["runners.cl"]["brands_mentioned"] == ["Nike", "Adidas"]
    assert srcs["runners.cl"]["opportunity"] == "Pedir alta"
    assert srcs["nandu.cl"]["mentions_brand"]


def test_limite_de_consultas_por_ronda(client: TestClient) -> None:
    bid = _create_brand(client, ["a ver 1", "a ver 2", "a ver 3"])
    r = client.post(f"/api/v1/geo/brands/{bid}/rounds?repetitions=10")  # 3 × 2 × 10 = 60 > 40
    assert r.status_code == 400
    assert "60 consultas" in r.json()["detail"]


def test_motor_no_disponible(client: TestClient) -> None:
    bid = _create_brand(client, ["¿Qué zapatillas me compro?"])
    r = client.post(f"/api/v1/geo/brands/{bid}/rounds?engine=chatgpt")
    assert r.status_code == 400
    assert "chatgpt" in r.json()["detail"]


def test_diagnostico_recomendaciones_e_informe(client: TestClient) -> None:
    bid = _create_brand(client, ["¿Cuáles son las mejores zapatillas para correr?"])
    rid = client.post(f"/api/v1/geo/brands/{bid}/rounds?repetitions=1").json()["id"]
    insight = client.get(f"/api/v1/geo/rounds/{rid}/insights").json()

    assert insight["error"] is None
    assert insight["overall"] == "Nike domina"
    assert insight["gaps"][0]["key_sources"] == ["runners.cl"]
    assert [r["priority"] for r in insight["recommendations"]] == ["alta", "baja"]

    report = client.get(f"/api/v1/geo/rounds/{rid}/report")
    assert report.headers["content-type"].startswith("text/markdown")
    text = report.text
    assert "# ¿Te recomiendan las IA? — Zapatillas Ñandú" in text
    assert "Nike domina" in text
    assert "> Hola, ¿nos dejas una reseña?" in text
    assert "| runners.cl | 1 | **No** | Pedir alta |" in text


def test_si_falla_el_analisis_la_ronda_termina_igual(
    client: TestClient, analyst: FakeAnalyst
) -> None:
    analyst.fail_analysis = True
    bid = _create_brand(client, ["¿Qué zapatillas me compro?"])
    rid = client.post(f"/api/v1/geo/brands/{bid}/rounds?repetitions=1").json()["id"]

    assert client.get(f"/api/v1/geo/rounds/{rid}").json()["status"] == "completed"
    insight = client.get(f"/api/v1/geo/rounds/{rid}/insights").json()
    assert "JSON" in insight["error"]
    assert insight["recommendations"] == []

    # Relanzar el análisis cuando la IA ya responde bien
    analyst.fail_analysis = False
    assert client.post(f"/api/v1/geo/rounds/{rid}/insights").status_code == 202
    insight = client.get(f"/api/v1/geo/rounds/{rid}/insights").json()
    assert insight["error"] is None and len(insight["recommendations"]) == 2


def test_historial_entre_rondas(client: TestClient) -> None:
    bid = _create_brand(client, ["¿Qué zapatillas me compro?"])
    client.post(f"/api/v1/geo/brands/{bid}/rounds?repetitions=1&engine=velum_search")
    client.post(f"/api/v1/geo/brands/{bid}/rounds?repetitions=1&engine=gemini")

    history = client.get(f"/api/v1/geo/brands/{bid}/history").json()
    assert [h["appearance_rate"] for h in history] == [0.0, 100.0]
    assert history[1]["by_engine"] == {"gemini": 100.0}
    assert len(client.get(f"/api/v1/geo/brands/{bid}/rounds").json()) == 2


def test_editar_y_borrar(client: TestClient, tmp_path: Path) -> None:
    bid = _create_brand(client, ["¿Qué zapatillas me compro?"])
    pid = client.get(f"/api/v1/geo/brands/{bid}/prompts").json()[0]["id"]

    brand = client.patch(
        f"/api/v1/geo/brands/{bid}", json={"competitors": ["Nike", "MASVET"]}
    ).json()
    assert brand["competitors"] == ["Nike", "MASVET"] and brand["name"] == "Zapatillas Ñandú"
    assert (
        client.put(f"/api/v1/geo/prompts/{pid}", json={"text": "¿Zapatillas baratas?"}).json()[
            "text"
        ]
        == "¿Zapatillas baratas?"
    )

    client.post(f"/api/v1/geo/brands/{bid}/rounds?repetitions=1")
    assert client.delete(f"/api/v1/geo/brands/{bid}").status_code == 204
    assert client.get(f"/api/v1/geo/brands/{bid}").status_code == 404
    for collection in ("prompts", "rounds", "responses", "mentions", "sources", "insights"):
        data = json.loads((tmp_path / f"{collection}.json").read_text())
        assert data == {}, collection


def test_auditoria_requiere_web(client: TestClient) -> None:
    bid = client.post("/api/v1/geo/brands", json={"name": "Sin web"}).json()["id"]
    assert client.post(f"/api/v1/geo/brands/{bid}/audit").status_code == 400
    assert client.get(f"/api/v1/geo/brands/{bid}/audit").status_code == 404


def test_parse_json_tolera_razonamiento_y_bloques() -> None:
    raw = '<think>pienso...</think>```json\n{"brands": []}\n```'
    assert analyzer.parse_json(raw, analyzer.SentimentResult).brands == []
    with pytest.raises(ValueError):
        analyzer.parse_json("sin json", analyzer.SentimentResult)


def test_404s(client: TestClient) -> None:
    assert client.get("/api/v1/geo/brands/nope").status_code == 404
    assert client.get("/api/v1/geo/rounds/nope").status_code == 404
    assert client.delete("/api/v1/geo/prompts/nope").status_code == 404
