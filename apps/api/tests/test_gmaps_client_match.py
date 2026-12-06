"""Emparejamiento de la pyme cliente con su ficha de Google Maps (sin red)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import BaseModel

from app.agents.tools.base import AgentTool
from app.agents.tools.gmaps_tool import GmapsCompetitorsTool
from app.agents.tools.registry import ToolRegistry
from app.channels.whatsapp.actions import format_gmaps
from app.channels.whatsapp.bot import Job, WhatsAppAgent
from app.channels.whatsapp.sessions import Session, SessionStore
from app.core.logging import configure_logging
from app.main import app
from app.modules.gmaps.apify_client import (
    PLACES_ACTOR_ID,
    REVIEWS_ACTOR_ID,
    GmapsApifyCollector,
)
from app.modules.gmaps.links import is_maps_url, place_id_from_url, resolve_maps_url
from app.modules.gmaps.matching import (
    ClientNotConfirmedError,
    clean_business_name,
    decide_match,
    rank_candidates,
    resolve_choice,
)
from app.modules.gmaps.schemas import Client, ClientCompetitor, GmapsAnalyzeRequest, PlaceProfile
from app.modules.gmaps.service import GmapsService, get_gmaps_service
from app.modules.gmaps.storage import GmapsStorage
from tests.test_whatsapp import FakeSender, ScriptedModel, say

NOW = datetime(2026, 12, 6, 10, 0, 0, tzinfo=UTC)
CITY = "Viña del Mar"
THRESHOLDS = {"high": 90.0, "min_margin": 10.0, "low": 60.0}


@dataclass
class _Run:
    status: str
    default_dataset_id: str


class SearchAwareApify:
    """Devuelve locales distintos según el texto buscado o el link, como Maps."""

    def __init__(
        self,
        places_by_search: dict[str, list[dict[str, Any]]] | None = None,
        places_by_url: dict[str, list[dict[str, Any]]] | None = None,
    ) -> None:
        self.places_by_search = places_by_search or {}
        self.places_by_url = places_by_url or {}
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._datasets: dict[str, list[dict[str, Any]]] = {}

    def actor(self, actor_id: str) -> Any:
        parent = self

        class _Actor:
            def call(self, *, run_input: dict[str, Any], **_: Any) -> _Run:
                parent.calls.append((actor_id, run_input))
                dataset_id = f"ds_{len(parent.calls)}"
                items: list[dict[str, Any]] = []
                if actor_id == PLACES_ACTOR_ID:
                    for search in run_input.get("searchStringsArray") or []:
                        items += parent.places_by_search.get(search.lower(), [])
                    for start in run_input.get("startUrls") or []:
                        items += parent.places_by_url.get(start["url"], [])
                parent._datasets[dataset_id] = items
                return _Run(status="SUCCEEDED", default_dataset_id=dataset_id)

        return _Actor()

    def dataset(self, dataset_id: str) -> Any:
        items = self._datasets.get(dataset_id, [])

        class _Dataset:
            def iterate_items(self) -> list[dict[str, Any]]:
                return list(items)

        return _Dataset()

    def searches(self) -> list[str]:
        return [
            s
            for actor_id, run_input in self.calls
            if actor_id == PLACES_ACTOR_ID
            for s in run_input.get("searchStringsArray") or []
        ]

    def actor_runs(self, actor_id: str) -> int:
        return sum(1 for called, _ in self.calls if called == actor_id)


def _place(
    place_id: str,
    title: str,
    categories: tuple[str, ...] = ("Veterinario",),
    address: str = "Viña del Mar, Valparaíso",
) -> dict[str, Any]:
    return {
        "placeId": place_id,
        "title": title,
        "categories": list(categories),
        "address": address,
        "totalScore": 4.5,
        "reviewsCount": 40,
        "imagesCount": 10,
    }


COMPETITORS = [
    _place("place_comp_a", "Hospital Veterinario Del Mar"),
    _place("place_comp_b", "Clínica Veterinaria Los Pinos"),
]
BRANCHES = [
    _place("place_renaca", "Veterinaria Patitas Reñaca"),
    _place("place_vina", "Veterinaria Patitas Viña"),
]


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> datetime:
        return self.now


def _service(
    tmp_path: Path,
    fake: SearchAwareApify,
    clock: Clock | None = None,
    url_resolver: Any = None,
) -> GmapsService:
    configure_logging(tmp_path / "logs", emit_stderr=False)
    return GmapsService(
        GmapsStorage(tmp_path / "gmaps", base_dir=tmp_path),
        collector_factory=lambda: GmapsApifyCollector(client=fake),
        now_provider=clock or (lambda: NOW),
        url_resolver=url_resolver,
    )


def _request(client_name: str | None = "Patitas", **extra: Any) -> GmapsAnalyzeRequest:
    return GmapsAnalyzeRequest(
        pyme_type="veterinaria",
        city=CITY,
        client_name=client_name,
        max_competitors=2,
        max_reviews_per_place=5,
        **extra,
    )


def _rank(
    client_name: str,
    *places: dict[str, Any],
    pyme_type: str = "veterinaria",
    location: str | None = None,
) -> list[Any]:
    profiles = [
        PlaceProfile(
            place_id=p["placeId"],
            name=p["title"],
            categories=p["categories"],
            address=p["address"],
        )
        for p in places
    ]
    return rank_candidates(client_name, profiles, pyme_type=pyme_type, location=location)


# ---------- puntaje y decisión ----------


def test_partial_name_scores_100_and_is_picked() -> None:
    ranked = _rank("Patitas", _place("p", "Veterinaria Patitas"))
    assert ranked[0].score == 100.0
    assert decide_match(ranked, **THRESHOLDS)[0] == "ok"


@pytest.mark.parametrize(
    ("client_name", "maps_name"),
    [
        ("patitas", "Clínica Veterinaria Patitas Felices"),
        ("Patitas", "Veterinaria Patitas Felices"),
    ],
)
def test_single_longer_name_is_picked_with_91_8(client_name: str, maps_name: str) -> None:
    # nombre: (token_set 100 + token_sort 63.6) / 2 = 81.8; +10 categoría veterinaria
    # = 91.8 >= 90 y sin segundo candidato: se elige directo.
    ranked = _rank(client_name, _place("p", maps_name))
    assert ranked[0].score == pytest.approx(91.8, abs=0.05)
    assert decide_match(ranked, **THRESHOLDS)[0] == "ok"


def test_location_bonus_only_with_client_location() -> None:
    place = _place(
        "p", "Clínica Veterinaria Patitas Felices", address="Av. Libertad 1234, Viña del Mar"
    )
    assert _rank("patitas", place)[0].score == pytest.approx(91.8, abs=0.05)
    assert _rank("patitas", place, location=CITY)[0].score == pytest.approx(96.8, abs=0.05)
    assert _rank("patitas", place, location="Av. Libertad 1234")[0].score == pytest.approx(
        96.8, abs=0.05
    )
    assert _rank("patitas", place, location="Av. Valparaíso 50")[0].score == pytest.approx(
        91.8, abs=0.05
    )


def test_rubro_without_rules_has_neutral_category() -> None:
    taller = _place("t", "Mecánica Don Pepe", ("Taller de reparación de automóviles",))
    ranked = _rank("Mecánica Don Pepe", taller, pyme_type="taller mecánico")
    assert ranked[0].score == 100.0
    assert decide_match(ranked, **THRESHOLDS)[0] == "ok"


def test_two_branches_tie_is_ambiguous() -> None:
    ranked = _rank("Patitas", *BRANCHES)
    status, candidates = decide_match(ranked, **THRESHOLDS)
    assert status == "ambiguous"
    assert {c.place_id for c in candidates} == {"place_renaca", "place_vina"}
    assert ranked[0].score - ranked[1].score < THRESHOLDS["min_margin"]


def test_pet_shop_loses_by_category() -> None:
    pet_shop = _place("p_shop", "Patitas Pet Shop", ("Tienda de mascotas",))
    ranked = _rank("Patitas", pet_shop, _place("p_vet", "Veterinaria Patitas"))
    status, picked = decide_match(ranked, **THRESHOLDS)
    assert status == "ok" and picked[0].place_id == "p_vet"
    assert ranked[1].score == pytest.approx(65.4, abs=0.05)
    # Solo, el pet shop no se elige directo: se le pregunta al cliente.
    assert decide_match(_rank("Patitas", pet_shop), **THRESHOLDS)[0] == "ambiguous"


def test_other_rubro_with_same_word_is_not_picked() -> None:
    ranked = _rank("Max", _place("m", "Ferretería Max", ("Ferretería",)))
    assert ranked[0].score < THRESHOLDS["high"]
    assert decide_match(ranked, **THRESHOLDS)[0] != "ok"


@pytest.mark.parametrize(
    ("client_name", "maps_name"),
    [
        ("PÁTITAS", "Veterinaria Patitas"),
        ("pátitas", "VETERINARIA PATITAS"),
        ("Patitas", "Clínica Veterinária Pátitas"),
    ],
)
def test_accents_and_case_do_not_matter(client_name: str, maps_name: str) -> None:
    ranked = _rank(client_name, _place("p", maps_name))
    assert ranked[0].score == 100.0


def test_empty_name_after_cleaning_falls_back_to_full_name() -> None:
    assert clean_business_name("Clínica Veterinaria", "veterinaria") == "clinica veterinaria"
    ranked = _rank("Clínica Veterinaria", _place("p", "Clínica Veterinaria"))
    assert ranked[0].score == 100.0


def test_choice_resolution() -> None:
    candidates = decide_match(_rank("Patitas", *BRANCHES), **THRESHOLDS)[1]
    ids = [c.place_id for c in candidates]
    thresholds = {"high": 90.0, "min_margin": 10.0}
    assert resolve_choice("2", candidates, **thresholds) == ids[1]
    assert resolve_choice("la 1", candidates, **thresholds) == ids[0]
    assert resolve_choice("la de Reñaca", candidates, **thresholds) == "place_renaca"
    assert resolve_choice("Veterinaria Patitas Viña", candidates, **thresholds) == "place_vina"
    assert resolve_choice("7", candidates, **thresholds) is None
    assert resolve_choice("Veterinaria Patitas", candidates, **thresholds) is None


# ---------- links ----------


def test_short_link_is_resolved_before_use() -> None:
    long_url = "https://www.google.com/maps/place/Veterinaria+Patitas/@-33.0,-71.5,17z"
    seen: list[str] = []

    def fake_get(url: str) -> httpx.Response:
        seen.append(url)
        return httpx.Response(302, headers={"location": long_url})

    assert resolve_maps_url("https://maps.app.goo.gl/abc123", http_get=fake_get) == long_url
    assert seen == ["https://maps.app.goo.gl/abc123"]


def test_maps_url_validation_and_place_id() -> None:
    assert is_maps_url("https://maps.app.goo.gl/abc")
    assert is_maps_url("https://www.google.cl/maps/place/X")
    assert not is_maps_url("https://evil.example/maps/place/X")
    assert not is_maps_url("https://www.google.com/search?q=x")
    with pytest.raises(ValueError):
        resolve_maps_url("https://evil.example/maps")
    url = "https://www.google.com/maps/search/?api=1&query=x&query_place_id=ChIJabc"
    assert place_id_from_url(url) == "ChIJabc"
    assert place_id_from_url("https://www.google.com/maps/place/?q=place_id:ChIJxyz") == "ChIJxyz"


# ---------- servicio ----------


async def test_partial_name_found_by_searching_the_name(tmp_path: Path) -> None:
    fake = SearchAwareApify(
        {"veterinaria": COMPETITORS, "patitas": [_place("place_patitas", "Veterinaria Patitas")]}
    )
    res = await _service(tmp_path, fake).analyze_competitors(_request("Patitas"))

    assert fake.searches() == ["Patitas", "veterinaria"]
    assert res.status == "ok"
    assert res.match is not None and res.match.method == "search"
    assert res.client_benchmark is not None
    assert res.client_benchmark.place.place_id == "place_patitas"
    assert res.client is not None and res.client.place_id == "place_patitas"


async def test_confirmed_place_is_reused_without_matching_again(tmp_path: Path) -> None:
    fake = SearchAwareApify(
        {"veterinaria": COMPETITORS, "patitas": [_place("place_patitas", "Veterinaria Patitas")]}
    )
    service = _service(tmp_path, fake)
    await service.analyze_competitors(_request("Patitas"))
    again = await service.analyze_competitors(_request("Patitas"))

    assert fake.searches().count("Patitas") == 1
    assert again.match is not None and again.match.method == "stored"


async def test_two_branches_ask_and_produce_no_report(tmp_path: Path) -> None:
    fake = SearchAwareApify({"veterinaria": BRANCHES + COMPETITORS, "patitas": BRANCHES})
    service = _service(tmp_path, fake)
    with pytest.raises(ClientNotConfirmedError) as info:
        await service.analyze_competitors(_request("Patitas"))

    assert info.value.result.status == "ambiguous"
    assert {c.place_id for c in info.value.result.candidates} == {"place_renaca", "place_vina"}
    assert fake.actor_runs(REVIEWS_ACTOR_ID) == 0
    assert "veterinaria" not in fake.searches()
    client = service.storage.list_clients()[0]
    assert client.place_id is None
    assert len(client.pending_candidates) == 2
    assert service.storage.list_jobs()[0].status == "skipped"


async def test_cache_alone_never_decides_for_unconfirmed_client(tmp_path: Path) -> None:
    # La caché tiene solo la sucursal de Reñaca, guardada como competidor de otro cliente.
    fake = SearchAwareApify({"veterinaria": COMPETITORS, "patitas": BRANCHES})
    service = _service(tmp_path, fake)
    other = service.storage.upsert_client(
        Client(name="Otra Vet", pyme_type="veterinaria", city=CITY, refresh_weekday=0)
    )
    renaca = next(p for p in BRANCHES if p["placeId"] == "place_renaca")
    service.storage.upsert_place(
        PlaceProfile(
            place_id="place_renaca",
            name=renaca["title"],
            categories=renaca["categories"],
            address=renaca["address"],
        )
    )
    service.storage.upsert_client_competitors(
        [ClientCompetitor(client_id=other.client_id, place_id="place_renaca")]
    )

    with pytest.raises(ClientNotConfirmedError) as info:
        await service.analyze_competitors(_request("Patitas"))

    assert fake.searches() == ["Patitas"]
    assert info.value.result.status == "ambiguous"
    assert {c.place_id for c in info.value.result.candidates} == {"place_renaca", "place_vina"}


async def test_name_search_places_never_become_competitors(tmp_path: Path) -> None:
    pet_shop = _place("place_petshop", "Patitas Pet Shop", ("Tienda de mascotas",))
    fake = SearchAwareApify(
        {
            "veterinaria": [pet_shop, *COMPETITORS],
            "patitas": [_place("place_patitas", "Veterinaria Patitas"), pet_shop],
            "bigotes": [_place("place_bigotes", "Veterinaria Bigotes")],
        }
    )
    service = _service(tmp_path, fake)
    for name in ("Patitas", "Bigotes", "Patitas", "Bigotes"):
        res = await service.analyze_competitors(_request(name))
        assert "place_petshop" not in {c.place.place_id for c in res.competitors}

    assert service.storage.get_place("place_petshop") is not None
    linked = {
        link.place_id
        for client in service.storage.list_clients()
        for link in service.storage.list_client_competitors(client.client_id)
    }
    assert "place_petshop" not in linked
    assert linked <= {"place_comp_a", "place_comp_b", "place_patitas", "place_bigotes"}


async def test_choice_uses_pending_candidates_until_they_expire(tmp_path: Path) -> None:
    fake = SearchAwareApify({"veterinaria": COMPETITORS, "patitas": BRANCHES})
    clock = Clock()
    service = _service(tmp_path, fake, clock)
    with pytest.raises(ClientNotConfirmedError) as info:
        await service.analyze_competitors(_request("Patitas"))
    second = info.value.result.candidates[1].place_id

    clock.now = NOW + timedelta(minutes=31)
    with pytest.raises(ClientNotConfirmedError) as expired:
        await service.analyze_competitors(_request("Patitas", client_choice="2"))
    assert expired.value.result.status == "ambiguous"
    assert len(expired.value.result.candidates) == 2

    clock.now = NOW + timedelta(minutes=35)
    res = await service.analyze_competitors(_request("Patitas", client_choice="2"))
    assert res.match is not None and res.match.method == "choice"
    assert res.client is not None and res.client.place_id == second
    assert res.client.pending_candidates == []
    assert fake.searches().count("Patitas") == 1


async def test_unmatched_choice_shows_options_again(tmp_path: Path) -> None:
    fake = SearchAwareApify({"patitas": BRANCHES})
    service = _service(tmp_path, fake)
    with pytest.raises(ClientNotConfirmedError):
        await service.analyze_competitors(_request("Patitas"))
    with pytest.raises(ClientNotConfirmedError) as again:
        await service.analyze_competitors(_request("Patitas", client_choice="la de Concón"))
    assert again.value.result.status == "ambiguous"
    assert len(again.value.result.candidates) == 2


async def test_not_found_produces_no_report(tmp_path: Path) -> None:
    fake = SearchAwareApify(
        {"veterinaria": COMPETITORS, "max": [_place("m", "Ferretería Max", ("Ferretería",))]}
    )
    with pytest.raises(ClientNotConfirmedError) as info:
        await _service(tmp_path, fake).analyze_competitors(_request("Max"))

    assert info.value.result.status == "not_found"
    assert info.value.result.candidates == []
    assert "link" in info.value.result.message
    assert fake.actor_runs(REVIEWS_ACTOR_ID) == 0


async def test_empty_cleaned_name_does_not_crash(tmp_path: Path) -> None:
    fake = SearchAwareApify({"clínica veterinaria": COMPETITORS})
    with pytest.raises(ClientNotConfirmedError) as info:
        await _service(tmp_path, fake).analyze_competitors(_request("Clínica Veterinaria"))
    assert info.value.result.status == "not_found"


async def test_place_id_skips_the_search(tmp_path: Path) -> None:
    fake = SearchAwareApify({"veterinaria": COMPETITORS})
    service = _service(tmp_path, fake)
    service.storage.upsert_place(
        PlaceProfile(place_id="place_patitas", name="Veterinaria Patitas", address=CITY)
    )
    res = await service.analyze_competitors(_request("Patitas", client_place_id="place_patitas"))

    assert fake.searches() == ["veterinaria"]
    assert res.match is not None and res.match.method == "place_id"
    assert res.match.score is None
    assert res.client is not None and res.client.place_id == "place_patitas"


async def test_link_wins_over_stored_place_id(tmp_path: Path) -> None:
    fake = SearchAwareApify({"veterinaria": COMPETITORS})
    service = _service(tmp_path, fake)
    for place_id, name in (("place_a", "Veterinaria Patitas"), ("place_b", "Patitas Centro")):
        service.storage.upsert_place(PlaceProfile(place_id=place_id, name=name, address=CITY))
    await service.analyze_competitors(_request("Patitas", client_place_id="place_a"))

    link = "https://www.google.com/maps/search/?api=1&query=Patitas&query_place_id=place_b"
    res = await service.analyze_competitors(_request("Patitas", client_maps_url=link))

    assert res.match is not None and res.match.method == "link"
    assert res.client is not None and res.client.place_id == "place_b"
    assert service.storage.list_clients()[0].place_id == "place_b"


async def test_short_link_is_resolved_then_fetched(tmp_path: Path) -> None:
    long_url = "https://www.google.com/maps/place/Veterinaria+Patitas/@-33.0,-71.5,17z"
    fake = SearchAwareApify(
        {"veterinaria": COMPETITORS},
        places_by_url={long_url: [_place("place_patitas", "Veterinaria Patitas")]},
    )

    def fake_get(url: str) -> httpx.Response:
        return httpx.Response(302, headers={"location": long_url})

    service = _service(tmp_path, fake, url_resolver=partial(resolve_maps_url, http_get=fake_get))
    res = await service.analyze_competitors(
        _request("Patitas", client_maps_url="https://maps.app.goo.gl/abc123")
    )

    start_urls = [
        run_input["startUrls"][0]["url"]
        for actor_id, run_input in fake.calls
        if actor_id == PLACES_ACTOR_ID and "startUrls" in run_input
    ]
    assert start_urls == [long_url]
    assert res.client is not None and res.client.place_id == "place_patitas"


async def test_bad_link_is_not_found(tmp_path: Path) -> None:
    fake = SearchAwareApify({"veterinaria": COMPETITORS})
    with pytest.raises(ClientNotConfirmedError) as info:
        await _service(tmp_path, fake).analyze_competitors(
            _request("Patitas", client_maps_url="https://evil.example/maps/place/x")
        )
    assert info.value.result.status == "not_found"
    assert fake.calls == []


async def test_without_client_name_only_market_analysis(tmp_path: Path) -> None:
    fake = SearchAwareApify({"veterinaria": COMPETITORS})
    res = await _service(tmp_path, fake).analyze_competitors(_request(None))
    assert res.status == "ok" and res.match is None and res.client_benchmark is None
    assert fake.searches() == ["veterinaria"]


# ---------- HTTP, tool y WhatsApp ----------


def test_http_ambiguous_is_409_and_not_found_is_404(tmp_path: Path) -> None:
    fake = SearchAwareApify({"veterinaria": COMPETITORS, "patitas": BRANCHES})
    app.dependency_overrides[get_gmaps_service] = lambda: _service(tmp_path, fake)
    try:
        client = TestClient(app)
        body = {"pyme_type": "veterinaria", "city": CITY, "max_competitors": 2}

        ambiguous = client.post("/api/v1/gmaps/analyze", json={**body, "client_name": "Patitas"})
        assert ambiguous.status_code == 409
        detail = ambiguous.json()["detail"]
        assert detail["status"] == "ambiguous" and len(detail["candidates"]) == 2
        assert "summary" not in ambiguous.json()

        missing = client.post("/api/v1/gmaps/analyze", json={**body, "client_name": "Zorro"})
        assert missing.status_code == 404
        assert missing.json()["detail"]["status"] == "not_found"
    finally:
        app.dependency_overrides.clear()


async def test_tool_returns_question_instead_of_report(tmp_path: Path) -> None:
    fake = SearchAwareApify({"veterinaria": COMPETITORS, "patitas": BRANCHES})
    tool = GmapsCompetitorsTool(service=_service(tmp_path, fake))
    result = await tool.invoke({"pyme_type": "veterinaria", "city": CITY, "client_name": "Patitas"})

    assert result.ok and result.data is not None
    assert result.data["status"] == "ambiguous"
    assert "summary" not in result.data
    assert "client_choice" in tool.definition().parameters["properties"]


def test_format_gmaps_question_and_match_note() -> None:
    question = format_gmaps(
        {
            "status": "ambiguous",
            "message": "Encontré más de un negocio parecido a «Patitas».",
            "candidates": [
                {
                    "place_id": "a",
                    "name": "Veterinaria Patitas Reñaca",
                    "address": "Av. Borgoño 1",
                    "rating": 4.6,
                },
                {
                    "place_id": "b",
                    "name": "Veterinaria Patitas Viña",
                    "address": None,
                    "rating": 4.2,
                },
            ],
        }
    )[0]
    assert "1. *Veterinaria Patitas Reñaca* — Av. Borgoño 1 (4.6⭐)" in question
    assert "2. *Veterinaria Patitas Viña* (4.2⭐)" in question

    notice = "Analicé tu ficha *Veterinaria Patitas* (Av. Libertad 1). Si no es tu negocio, mándame el link de Maps."
    for method, shown in (("search", True), ("choice", True), ("link", False), ("stored", False)):
        report = format_gmaps(
            {
                "status": "ok",
                "match": {
                    "name": "Veterinaria Patitas",
                    "address": "Av. Libertad 1",
                    "method": method,
                },
                "summary": {"total_competitors": 1, "pyme_type": "veterinaria", "city": CITY},
            }
        )[0]
        assert (notice in report) is shown, method


class _SpyInput(BaseModel):
    pyme_type: str | None = None
    city: str | None = None


class _SpyInstagramTool(AgentTool[_SpyInput]):
    name = "instagram_scrape_top_competitors"
    description = "spy"
    args_schema = _SpyInput

    def __init__(self) -> None:
        self.calls = 0

    async def execute(self, args: _SpyInput) -> dict[str, Any]:
        self.calls += 1
        return {}


async def test_diagnosis_stops_and_asks_when_business_is_ambiguous(tmp_path: Path) -> None:
    fake = SearchAwareApify({"veterinaria": COMPETITORS, "patitas": BRANCHES})
    registry = ToolRegistry()
    registry.register(GmapsCompetitorsTool(service=_service(tmp_path, fake)))
    spy = _SpyInstagramTool()
    registry.register(spy)
    model = ScriptedModel()
    agent = WhatsAppAgent(SessionStore(tmp_path / "wa"), registry, model)
    phone = "56911111111"
    session = await agent.sessions.save(
        Session(phone=phone, business="Patitas", category="veterinaria", city=CITY)
    )
    job = Job(
        [agent._step(n, {}, session) for n in ("gmaps_analyze_competitors", spy.name)],
        advise=True,
    )
    sender = FakeSender()
    await agent.run_job(phone, job, sender)

    assert spy.calls == 0
    assert model.calls == []
    bodies = [body for _, body in sender.sent]
    assert len(bodies) == 1
    assert "1. *Veterinaria Patitas" in bodies[0] and "2. *Veterinaria Patitas" in bodies[0]
    saved = await agent.sessions.get(phone)
    assert not saved.is_busy()
    assert saved.last_diagnosis is None


async def _run_diagnosis(tmp_path: Path, service: GmapsService, model: ScriptedModel) -> list[str]:
    registry = ToolRegistry()
    registry.register(GmapsCompetitorsTool(service=service))
    agent = WhatsAppAgent(SessionStore(tmp_path / "wa"), registry, model)
    phone = "56922222222"
    session = await agent.sessions.save(
        Session(phone=phone, business="Patitas", category="veterinaria", city=CITY)
    )
    job = Job([agent._step("gmaps_analyze_competitors", {}, session)], advise=True)
    sender = FakeSender()
    await agent.run_job(phone, job, sender)
    return [body for _, body in sender.sent]


ADVICE = "Tu negocio va bien. *3 cosas para hacer esta semana:* ..."


async def test_diagnosis_starts_with_match_notice_when_found_by_search(tmp_path: Path) -> None:
    fake = SearchAwareApify(
        {"veterinaria": COMPETITORS, "patitas": [_place("place_patitas", "Veterinaria Patitas")]}
    )
    bodies = await _run_diagnosis(tmp_path, _service(tmp_path, fake), ScriptedModel(say(ADVICE)))

    assert bodies == [
        "Analicé tu ficha *Veterinaria Patitas* (Viña del Mar, Valparaíso). "
        f"Si no es tu negocio, mándame el link de Maps.\n\n{ADVICE}"
    ]


async def test_diagnosis_has_no_notice_with_stored_place(tmp_path: Path) -> None:
    fake = SearchAwareApify(
        {"veterinaria": COMPETITORS, "patitas": [_place("place_patitas", "Veterinaria Patitas")]}
    )
    service = _service(tmp_path, fake)
    await service.analyze_competitors(_request("Patitas"))

    bodies = await _run_diagnosis(tmp_path, service, ScriptedModel(say(ADVICE)))

    assert bodies == [ADVICE]
    assert fake.searches().count("Patitas") == 1
