"""Pruebas de la capa estandarizada de Agent Tools (GMaps + Instagram + GEO + Registry + API)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.agents.tools import (
    GeoAnalysisTool,
    GeoWebsiteAuditTool,
    GmapsCompetitorsTool,
    InstagramCompetitorsTool,
    build_default_registry,
    get_tool_registry,
)
from app.core.logging import configure_logging
from app.main import app
from app.modules.geo import audit, sources, web
from app.modules.geo.store import JsonStore
from app.modules.gmaps.apify_client import GmapsApifyCollector
from app.modules.gmaps.service import GmapsService
from app.modules.gmaps.storage import GmapsStorage
from app.modules.instagram.apify_client import ApifyInstagramScraper
from app.modules.instagram.service import InstagramService
from app.modules.instagram.storage import InstagramStorage
from tests.test_geo import BasicEngine, FakeAnalyst, SearchEngine, fake_fetch
from tests.test_gmaps import FakeGmapsApifyClient, _sample_places, _sample_reviews
from tests.test_instagram import _default_fake_apify, _mock_downloader


@pytest.fixture(autouse=True)
def stub_geo_network(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sources, "fetch", fake_fetch)

    async def fake_audit_fetch(url: str) -> web.Page:
        if url.endswith("/robots.txt"):
            return web.Page(url=url, status=200, html="User-agent: *\nAllow: /\n")
        return web.Page(
            url=url,
            status=200,
            html='<html><head><title>Ñandú</title><meta name="description" content="Zapatillas">'
            '<script type="application/ld+json">{"@type":"Organization"}</script></head>'
            "<body><h1>Ñandú</h1>" + "running " * 350 + "</body></html>",
        )

    monkeypatch.setattr(audit, "fetch", fake_audit_fetch)


def _build_test_registry(tmp_path: Path):
    now = datetime(2026, 12, 6, 10, 0, 0, tzinfo=UTC)
    gmaps_storage = GmapsStorage(tmp_path / "data" / "gmaps", base_dir=tmp_path)
    gmaps_service = GmapsService(
        gmaps_storage,
        collector_factory=lambda: GmapsApifyCollector(
            client=FakeGmapsApifyClient(
                places_items=_sample_places(),
                reviews_items=_sample_reviews(now),
            )
        ),
        now_provider=lambda: now,
    )

    ig_storage = InstagramStorage(tmp_path / "data" / "instagram", base_dir=tmp_path)
    ig_service = InstagramService(
        ig_storage,
        scraper_factory=lambda: ApifyInstagramScraper(client=_default_fake_apify()),
        downloader_factory=lambda: _mock_downloader(ig_storage),
    )

    geo_store = JsonStore(tmp_path / "data" / "geo")
    geo_engines = {"velum_search": BasicEngine(), "gemini": SearchEngine()}

    return build_default_registry(
        gmaps_tool=GmapsCompetitorsTool(service=gmaps_service),
        instagram_tool=InstagramCompetitorsTool(service=ig_service),
        geo_analysis_tool=GeoAnalysisTool(
            store=geo_store,
            engines=geo_engines,
            analyst=FakeAnalyst(),
        ),
        geo_audit_tool=GeoWebsiteAuditTool(),
    )


def test_registry_exports_standard_and_openai_tool_schemas(tmp_path: Path) -> None:
    registry = _build_test_registry(tmp_path)
    names = [tool.name for tool in registry.list_definitions()]
    assert names == [
        "gmaps_analyze_competitors",
        "instagram_scrape_top_competitors",
        "geo_analyze_brand",
        "geo_audit_website",
    ]

    openai_tools = registry.to_openai_tools()
    assert len(openai_tools) == 4
    for spec in openai_tools:
        assert spec["type"] == "function"
        assert spec["function"]["name"] in names
        assert "properties" in spec["function"]["parameters"]


async def test_invoke_all_three_domain_tools_end_to_end(tmp_path: Path) -> None:
    logs_dir = configure_logging(tmp_path / "data" / "logs", emit_stderr=False)
    registry = _build_test_registry(tmp_path)

    # 1. Tool de Google Maps (Perfiles + Reseñas 24m + TTL 7d)
    gmaps_res = await registry.invoke(
        "gmaps_analyze_competitors",
        {
            "pyme_type": "veterinaria",
            "city": "Valparaíso, Chile",
            "client_name": "Clínica Veterinaria Cerro Alegre",
            "max_competitors": 2,
        },
    )
    assert gmaps_res.ok is True
    assert gmaps_res.data is not None
    assert gmaps_res.data["summary"]["total_competitors"] == 2
    assert len(gmaps_res.data["reviews"]) == 2

    # 2. Tool de Instagram (automático Top 3 + Cache-Aside)
    ig_miss = await registry.invoke(
        "instagram_scrape_top_competitors",
        {"pyme_type": "veterinaria", "city": "Santiago"},
    )
    assert ig_miss.ok is True
    assert ig_miss.data is not None
    assert ig_miss.data["cache_hit"] is False
    assert ig_miss.data["data"]["metadata"]["total_businesses"] == 3

    ig_hit = await registry.invoke(
        "instagram_scrape_top_competitors",
        {"pyme_type": "veterinaria", "city": "Santiago"},
    )
    assert ig_hit.ok is True
    assert ig_hit.data is not None
    assert ig_hit.data["cache_hit"] is True

    # 3. Tool de GEO análisis completo
    geo_res = await registry.invoke(
        "geo_analyze_brand",
        {
            "brand_name": "Zapatillas Ñandú",
            "aliases": ["Ñandú"],
            "competitors": ["Nike", "Adidas"],
            "website": "https://nandu.cl",
            "prompts": ["¿Cuáles son las mejores zapatillas para correr?"],
            "repetitions": 1,
        },
    )
    assert geo_res.ok is True
    assert geo_res.data is not None
    assert geo_res.data["round"]["status"] == "completed"
    assert geo_res.data["summary"]["appearances"] >= 1
    assert geo_res.data["audit"]["score"] > 0
    assert "# ¿Te recomiendan las IA? — Zapatillas Ñandú" in geo_res.data["report_markdown"]

    # 4. Tool de auditoría web GEO gratuita
    audit_res = await registry.invoke("geo_audit_website", {"website": "https://nandu.cl"})
    assert audit_res.ok is True
    assert audit_res.data is not None
    assert audit_res.data["score"] > 0

    # 5. Validación inválida retorna ToolResult(ok=False) sin lanzar excepción
    invalid_res = await registry.invoke("gmaps_analyze_competitors", {"pyme_type": ""})
    assert invalid_res.ok is False
    assert invalid_res.error is not None

    errors_log = [
        json.loads(line)
        for line in (logs_dir / "errors.log").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert any(entry["event"] == "agent_tool_validation_failed" for entry in errors_log)


def test_tools_http_endpoints(tmp_path: Path) -> None:
    registry = _build_test_registry(tmp_path)
    app.dependency_overrides[get_tool_registry] = lambda: registry
    try:
        client = TestClient(app)

        list_res = client.get("/api/v1/tools")
        assert list_res.status_code == 200
        assert len(list_res.json()) == 4

        openai_res = client.get("/api/v1/tools/openai")
        assert openai_res.status_code == 200
        assert all(item["type"] == "function" for item in openai_res.json())

        invoke_res = client.post(
            "/api/v1/tools/gmaps_analyze_competitors/invoke",
            json={"pyme_type": "veterinaria", "city": "Valparaíso, Chile", "max_competitors": 2},
        )
        assert invoke_res.status_code == 200
        assert invoke_res.json()["ok"] is True

        assert client.post("/api/v1/tools/inexistente/invoke", json={}).status_code == 404
    finally:
        app.dependency_overrides.clear()
