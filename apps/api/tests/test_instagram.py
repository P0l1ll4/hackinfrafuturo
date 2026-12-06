"""Pruebas unitarias, Cache-Aside, API HTTP, CLI y logs del módulo de Instagram."""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from app.core.logging import configure_logging
from app.main import app
from app.modules.instagram.apify_client import (
    PROFILE_ACTOR_ID,
    SEARCH_ACTOR_ID,
    ApifyInstagramScraper,
    ApifyScraperError,
    CompetitorDiscoveryError,
)
from app.modules.instagram.cli import main as cli_main
from app.modules.instagram.media_downloader import MediaDownloader
from app.modules.instagram.normalizer import (
    POST_ACTOR_ID,
    REEL_ACTOR_ID,
    build_cache_key,
    normalize_metrics,
    normalize_post_type,
    normalize_timestamp,
    slugify,
    validate_dataset_v1,
)
from app.modules.instagram.schemas import ScrapeRequest
from app.modules.instagram.service import (
    InstagramService,
    fail_interrupted_scrapes,
    get_instagram_service,
)
from app.modules.instagram.storage import InstagramStorage

MINIMAL_VALID_JPEG = bytes(
    [
        0xFF, 0xD8, 0xFF, 0xE0, 0x00, 0x10, 0x4A, 0x46, 0x49, 0x46, 0x00, 0x01,
        0x01, 0x00, 0x00, 0x01, 0x00, 0x01, 0x00, 0x00, 0xFF, 0xDB, 0x00, 0x43,
        0x00, 0x08, 0x06, 0x06, 0x07, 0x06, 0x05, 0x08, 0x07, 0x07, 0x07, 0x09,
        0x09, 0x08, 0x0A, 0x0C, 0x14, 0x0D, 0x0C, 0x0B, 0x0B, 0x0C, 0x19, 0x12,
        0x13, 0x0F, 0x14, 0x1D, 0x1A, 0x1F, 0x1E, 0x1D, 0x1A, 0x1C, 0x1C, 0x20,
        0x24, 0x2E, 0x27, 0x20, 0x22, 0x2C, 0x23, 0x1C, 0x1C, 0x28, 0x37, 0x29,
        0x2C, 0x30, 0x31, 0x34, 0x34, 0x34, 0x1F, 0x27, 0x39, 0x3D, 0x38, 0x32,
        0x3C, 0x2E, 0x33, 0x34, 0x32, 0xFF, 0xC0, 0x00, 0x0B, 0x08, 0x00, 0x01,
        0x00, 0x01, 0x01, 0x01, 0x11, 0x00, 0xFF, 0xC4, 0x00, 0x14, 0x00, 0x01,
        0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
        0x00, 0x00, 0x00, 0x08, 0xFF, 0xC4, 0x00, 0x14, 0x10, 0x01, 0x00, 0x00,
        0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
        0x00, 0x00, 0xFF, 0xDA, 0x00, 0x08, 0x01, 0x01, 0x00, 0x00, 0x3F, 0x00,
        0x37, 0xFF, 0xD9,
    ]
)


@dataclass
class FakeRunModel:
    status: str
    default_dataset_id: str
    status_message: str | None = None


class FakeActorClient:
    def __init__(self, actor_id: str, parent: FakeApifyClient) -> None:
        self.actor_id = actor_id
        self.parent = parent

    def call(self, *, run_input: dict[str, Any]) -> Any:
        if self.parent.delay_seconds > 0:
            time.sleep(self.parent.delay_seconds)
        self.parent.calls.append((self.actor_id, run_input))
        if self.parent.fail_actor == self.actor_id:
            raise RuntimeError("Apify quota exceeded")
        return FakeRunModel(status="SUCCEEDED", default_dataset_id=f"ds_{self.actor_id}")


class FakeDatasetClient:
    def __init__(self, items: list[dict[str, Any]]) -> None:
        self._items = items

    def iterate_items(self) -> list[dict[str, Any]]:
        return list(self._items)


class FakeApifyClient:
    def __init__(
        self,
        *,
        search_items: list[dict[str, Any]] | None = None,
        profile_items: list[dict[str, Any]] | None = None,
        post_items: list[dict[str, Any]] | None = None,
        reel_items: list[dict[str, Any]] | None = None,
        fail_actor: str | None = None,
        delay_seconds: float = 0.0,
    ) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.fail_actor = fail_actor
        self.delay_seconds = delay_seconds
        self._datasets = {
            f"ds_{SEARCH_ACTOR_ID}": search_items or [],
            f"ds_{PROFILE_ACTOR_ID}": profile_items or [],
            f"ds_{POST_ACTOR_ID}": post_items or [],
            f"ds_{REEL_ACTOR_ID}": reel_items or [],
        }

    def actor(self, actor_id: str) -> FakeActorClient:
        return FakeActorClient(actor_id, self)

    def dataset(self, dataset_id: str) -> FakeDatasetClient:
        return FakeDatasetClient(self._datasets.get(dataset_id, []))


def _default_fake_apify(*, delay_seconds: float = 0.0) -> FakeApifyClient:
    return FakeApifyClient(
        search_items=[
            {"username": "vet_privada", "fullName": "Privada", "isPrivate": True, "followersCount": 90000},
            {"username": "vet_cuarta", "fullName": "Vet 4", "isPrivate": False, "followersCount": 2100},
            {"username": "vet_top2", "fullName": "Vet Top 2", "isPrivate": False},
            {"username": "vet_top1", "fullName": "Clínica Vet Top 1", "isPrivate": False, "followersCount": 31000},
            {"username": "vet_top3", "fullName": "Vet Top 3", "isPrivate": False, "followersCount": 7500},
        ],
        profile_items=[
            {"username": "vet_top2", "fullName": "Clínica Vet Top 2", "private": False, "followersCount": 18200}
        ],
        post_items=[
            {
                "ownerUsername": "vet_top1",
                "shortCode": "C9xYz123AbC",
                "url": "https://www.instagram.com/p/C9xYz123AbC/",
                "type": "Video",
                "timestamp": "2026-12-01T15:30:00Z",
                "caption": "Vacunación preventiva #Veterinaria #Santiago",
                "displayUrl": "https://cdn.example.test/reel-thumb.jpg",
                "likesCount": 450,
                "commentsCount": 32,
                "latestComments": [{"text": "NO DEBE GUARDARSE"}],
            },
            {
                "ownerUsername": "vet_top2",
                "shortCode": "IMG987654",
                "url": "https://www.instagram.com/p/IMG987654/",
                "type": "Sidecar",
                "timestamp": "2026-11-28T10:00:00-03:00",
                "caption": "Nutrición para cachorros",
                "hashtags": ["Nutricion", "Mascotas"],
                "displayUrl": "https://cdn.example.test/carousel-thumb.jpg",
                "likesCount": None,
                "commentsCount": None,
            },
        ],
        reel_items=[
            {
                "ownerUsername": "vet_top1",
                "shortCode": "C9xYz123AbC",
                "url": "https://www.instagram.com/p/C9xYz123AbC/",
                "type": "Clips",
                "timestamp": "2026-12-01T15:30:00Z",
                "caption": "Vacunación preventiva #Veterinaria #Santiago",
                "displayUrl": "https://cdn.example.test/reel-thumb.jpg",
                "likesCount": 450,
                "commentsCount": 32,
                "sharesCount": 115,
                "videoPlayCount": 8200,
            }
        ],
        delay_seconds=delay_seconds,
    )


def _mock_downloader(storage: InstagramStorage) -> MediaDownloader:
    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            200,
            content=MINIMAL_VALID_JPEG,
            headers={"content-type": "image/jpeg"},
        )
    )
    return MediaDownloader(
        data_dir=storage.data_dir,
        base_dir=storage.base_dir,
        http_client=httpx.Client(transport=transport),
    )


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def test_slugify_and_cache_key_rules() -> None:
    assert slugify("Viña del Mar") == "vina_del_mar"
    assert slugify("  Veterinaria  ") == "veterinaria"
    assert build_cache_key("veterinaria", "Santiago") == "veterinaria__santiago"
    assert build_cache_key("Clínica Dental", "Viña del Mar") == "clinica_dental__vina_del_mar"


@pytest.mark.parametrize(
    ("raw_item", "actor", "expected"),
    [
        ({"type": "Video"}, POST_ACTOR_ID, "reel"),
        ({"type": "Clips"}, POST_ACTOR_ID, "reel"),
        ({"type": "GraphImage"}, POST_ACTOR_ID, "image"),
        ({"type": "Sidecar"}, POST_ACTOR_ID, "carousel"),
        ({"type": "Image", "childPosts": [{"id": "1"}]}, POST_ACTOR_ID, "carousel"),
        ({"type": "GraphImage"}, REEL_ACTOR_ID, "reel"),
    ],
)
def test_normalize_post_type_strict(raw_item: dict[str, Any], actor: str, expected: str) -> None:
    assert normalize_post_type(raw_item, actor) == expected


def test_normalize_metrics_null_safe_and_ratios() -> None:
    assert normalize_metrics(
        {"likesCount": 450, "commentsCount": 32, "sharesCount": 115, "videoPlayCount": 8200}
    ) == {
        "likes": 450,
        "comments": 32,
        "shares": 115,
        "views": 8200,
        "comment_to_like_ratio": 0.0711,
        "share_rate": 0.014,
    }
    assert normalize_metrics({"likesCount": -1, "commentsCount": None, "sharesCount": None}) == {
        "likes": 0,
        "comments": 0,
        "shares": 0,
        "views": 0,
        "comment_to_like_ratio": 0.0,
        "share_rate": 0.0,
    }


def test_normalize_timestamp_iso_utc() -> None:
    assert normalize_timestamp("2026-12-01T12:30:00-03:00") == "2026-12-01T15:30:00Z"
    assert normalize_timestamp(1796139000) == "2026-12-01T15:30:00Z"


def test_discovery_enforces_top_3_limit() -> None:
    fake_apify = _default_fake_apify()
    scraper = ApifyInstagramScraper(top_competitors=3, discovery_search_limit=15, client=fake_apify)
    top_3 = scraper.discover_top_competitors("veterinaria", "Santiago")
    assert [acc.ig_handle for acc in top_3] == ["vet_top1", "vet_top2", "vet_top3"]
    assert [acc.followers_count for acc in top_3] == [31000, 18200, 7500]

    with pytest.raises(ValueError):
        ApifyInstagramScraper(top_competitors=4, client=fake_apify)


async def test_cache_aside_top_3_hit_miss_ttl_media_and_logs(tmp_path: Path) -> None:
    logs_dir = configure_logging(tmp_path / "data" / "logs", emit_stderr=False)
    storage = InstagramStorage(tmp_path / "data" / "instagram", base_dir=tmp_path)
    fake_apify = _default_fake_apify()
    current_now = datetime(2026, 12, 6, 3, 0, 0, tzinfo=UTC)

    service = InstagramService(
        storage,
        ttl_days=30,
        top_competitors=3,
        max_posts_per_profile=10,
        scraper_factory=lambda: ApifyInstagramScraper(
            max_posts_per_profile=10, top_competitors=3, client=fake_apify
        ),
        downloader_factory=lambda: _mock_downloader(storage),
        now_provider=lambda: current_now,
    )

    # 1. Cache Miss inicial
    miss = await service.get_or_scrape_dataset(
        ScrapeRequest(pyme_type="veterinaria", city="Santiago")
    )
    assert miss.status == "ready"
    assert miss.cache_hit is False
    assert miss.cache_key == "veterinaria__santiago"
    assert miss.data is not None
    validate_dataset_v1(miss.data.model_dump(mode="json"))

    assert [b.ig_handle for b in miss.data.businesses] == ["vet_top1", "vet_top2", "vet_top3"]
    assert [b.followers_count for b in miss.data.businesses] == [31000, 18200, 7500]
    assert miss.cache_entry.expires_at == (current_now + timedelta(days=30)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )

    # Verificar ahorro en Apify y descarga local de JPEG
    posts_call = next(c for c in fake_apify.calls if c[0] == POST_ACTOR_ID)
    assert posts_call[1]["resultsType"] == "posts"
    assert posts_call[1]["resultsLimit"] == 10
    assert len(posts_call[1]["directUrls"]) == 3

    calls_after_miss = len(fake_apify.calls)
    for business in miss.data.businesses:
        for post in business.posts:
            img_file = tmp_path / post.local_media_path
            assert img_file.exists()
            raw = img_file.read_bytes()
            assert raw.startswith(b"\xff\xd8\xff") and raw.endswith(b"\xff\xd9")

    # 2. Cache Hit inmediato ($0 Apify)
    hit = await service.get_or_scrape_dataset(
        ScrapeRequest(pyme_type="veterinaria", city="Santiago")
    )
    assert hit.status == "ready"
    assert hit.cache_hit is True
    assert len(fake_apify.calls) == calls_after_miss
    assert hit.data == miss.data

    # 3. Expiración TTL (+31 días) dispara nuevo Cache Miss
    current_now = current_now + timedelta(days=31)
    refreshed = await service.get_or_scrape_dataset(
        ScrapeRequest(pyme_type="veterinaria", city="Santiago")
    )
    assert refreshed.status == "ready"
    assert refreshed.cache_hit is False
    assert len(fake_apify.calls) > calls_after_miss

    # 4. Logs estructurados en app.log
    events = [record["event"] for record in _read_jsonl(logs_dir / "app.log")]
    assert "cache_miss_triggered" in events
    assert "discovery_completed" in events
    assert "instagram_etl_completed" in events
    assert "cache_hit" in events


async def test_concurrency_lock_and_interrupted_recovery(tmp_path: Path) -> None:
    logs_dir = configure_logging(tmp_path / "data" / "logs", emit_stderr=False)
    storage = InstagramStorage(tmp_path / "data" / "instagram", base_dir=tmp_path)
    fake_apify = _default_fake_apify(delay_seconds=0.15)

    service = InstagramService(
        storage,
        scraper_factory=lambda: ApifyInstagramScraper(client=fake_apify),
        downloader_factory=lambda: _mock_downloader(storage),
    )

    first, second = await asyncio.gather(
        service.get_or_scrape_dataset(ScrapeRequest(pyme_type="veterinaria", city="Santiago")),
        service.get_or_scrape_dataset(ScrapeRequest(pyme_type="veterinaria", city="Santiago")),
    )
    assert sorted([first.status, second.status]) == ["in_progress", "ready"]
    assert sum(1 for actor_id, _ in fake_apify.calls if actor_id == SEARCH_ACTOR_ID) == 1

    error_events = [r["event"] for r in _read_jsonl(logs_dir / "errors.log")]
    assert "cache_in_progress_blocked" in error_events

    # Simular un reinicio con una entrada huérfana en in_progress
    storage.update_cache_entry(
        cache_key="panaderia__valparaiso",
        pyme_type="panaderia",
        city="Valparaíso",
        status="in_progress",
    )
    assert await fail_interrupted_scrapes(storage) == 1
    assert storage.read_cache_index()["panaderia__valparaiso"].status == "failed"


async def test_errors_mark_failed_and_log_traceback(tmp_path: Path) -> None:
    logs_dir = configure_logging(tmp_path / "data" / "logs", emit_stderr=False)
    storage = InstagramStorage(tmp_path / "data" / "instagram", base_dir=tmp_path)

    # Error 1: descubrimiento vacío
    empty_service = InstagramService(
        storage,
        scraper_factory=lambda: ApifyInstagramScraper(client=FakeApifyClient(search_items=[])),
        downloader_factory=lambda: _mock_downloader(storage),
    )
    with pytest.raises(CompetitorDiscoveryError):
        await empty_service.get_or_scrape_dataset(
            ScrapeRequest(pyme_type="veterinaria", city="Santiago")
        )
    assert storage.read_cache_index()["veterinaria__santiago"].status == "failed"

    # Error 2: fallo en actor de Apify
    failing_service = InstagramService(
        storage,
        scraper_factory=lambda: ApifyInstagramScraper(
            client=FakeApifyClient(fail_actor=SEARCH_ACTOR_ID)
        ),
        downloader_factory=lambda: _mock_downloader(storage),
    )
    with pytest.raises(ApifyScraperError):
        await failing_service.get_or_scrape_dataset(
            ScrapeRequest(pyme_type="veterinaria", city="Santiago")
        )

    errors = _read_jsonl(logs_dir / "errors.log")
    assert any(r["event"] == "discovery_no_candidates" for r in errors)
    assert any(r["event"] == "apify_actor_failed" for r in errors)
    assert any(r["event"] == "instagram_etl_failed" and "traceback" in r.get("error", {}) for r in errors)


def test_instagram_http_routes_and_cli_rejects_handles(tmp_path: Path) -> None:
    storage = InstagramStorage(tmp_path / "data" / "instagram", base_dir=tmp_path)
    fake_apify = _default_fake_apify()
    service = InstagramService(
        storage,
        scraper_factory=lambda: ApifyInstagramScraper(client=fake_apify),
        downloader_factory=lambda: _mock_downloader(storage),
    )

    app.dependency_overrides[get_instagram_service] = lambda: service
    try:
        client = TestClient(app)
        res = client.post(
            "/api/v1/instagram/scrape",
            json={"pyme_type": "veterinaria", "city": "Santiago"},
        )
        assert res.status_code == 200
        body = res.json()
        assert body["status"] == "ready"
        assert body["cache_hit"] is False
        assert body["data"]["metadata"]["total_businesses"] == 3

        # Segundo llamado -> Cache Hit
        res2 = client.post(
            "/api/v1/instagram/scrape",
            json={"pyme_type": "veterinaria", "city": "Santiago"},
        )
        assert res2.status_code == 200
        assert res2.json()["cache_hit"] is True

        # Listar índice y obtener dataset cacheado
        cache_res = client.get("/api/v1/instagram/cache")
        assert cache_res.status_code == 200
        assert "veterinaria__santiago" in cache_res.json()

        ds_res = client.get("/api/v1/instagram/datasets/veterinaria__santiago")
        assert ds_res.status_code == 200
        assert ds_res.json()["schema_version"] == "1.0"

        assert client.get("/api/v1/instagram/datasets/no_existe").status_code == 404
    finally:
        app.dependency_overrides.clear()

    # CLI rechaza --handles (modo automático únicamente)
    assert cli_main(["--pyme-type", "veterinaria", "--city", "Santiago", "--handles", "@vet"]) == 2


def test_discovery_early_cutoff_aborts_after_timer_with_partial_profiles(tmp_path: Path) -> None:
    logs_dir = configure_logging(tmp_path / "data" / "logs", emit_stderr=False)

    partial_profiles = [
        {"username": "vet_uno", "fullName": "Vet Uno", "isPrivate": False, "followersCount": 1200},
        {"username": "vet_dos", "fullName": "Vet Dos", "isPrivate": False, "followersCount": 5400},
        {"username": "vet_tres", "fullName": "Vet Tres", "isPrivate": False, "followersCount": 3100},
        {"username": "vet_cuatro", "fullName": "Vet Cuatro", "isPrivate": False, "followersCount": 800},
    ]

    class PollingApifyClient:
        def __init__(self) -> None:
            self.status = "RUNNING"
            self.poll_calls = 0
            self.aborted = False
            self.aborted_gracefully: bool | None = None

        def actor(self, actor_id: str) -> Any:
            class _Actor:
                def start(self, *, run_input: dict[str, Any], **_: Any) -> dict[str, Any]:
                    assert actor_id == SEARCH_ACTOR_ID
                    assert run_input["searchLimit"] == 15
                    return {
                        "id": "run_search_1",
                        "status": "RUNNING",
                        "defaultDatasetId": "ds_partial",
                    }

            return _Actor()

        def run(self, run_id: str) -> Any:
            parent = self

            class _Run:
                def get(self) -> dict[str, Any]:
                    parent.poll_calls += 1
                    return {"id": run_id, "status": parent.status, "defaultDatasetId": "ds_partial"}

                def abort(self, *, gracefully: bool | None = None) -> dict[str, Any]:
                    parent.aborted = True
                    parent.aborted_gracefully = gracefully
                    parent.status = "ABORTED"
                    return {"id": run_id, "status": "ABORTED"}

                def wait_for_finish(self, **_: Any) -> dict[str, Any]:
                    return {"id": run_id, "status": parent.status}

            return _Run()

        def dataset(self, dataset_id: str) -> Any:
            parent = self

            class _Dataset:
                def get(self) -> dict[str, Any]:
                    # En los 2 primeros sondeos aún hay 0 perfiles; luego aparecen 4 (< 15) y se estanca.
                    count = 0 if parent.poll_calls <= 2 else len(partial_profiles)
                    return {"id": dataset_id, "itemCount": count, "cleanItemCount": count}

                def iterate_items(self) -> list[dict[str, Any]]:
                    return list(partial_profiles)

            return _Dataset()

    polling_client = PollingApifyClient()
    scraper = ApifyInstagramScraper(
        top_competitors=3,
        discovery_search_limit=15,
        discovery_min_profiles=2,
        discovery_cutoff_seconds=0.08,
        discovery_poll_interval_seconds=0.02,
        client=polling_client,
    )

    top_3 = scraper.discover_top_competitors("veterinaria", "Valparaíso")

    assert polling_client.aborted is True
    assert polling_client.aborted_gracefully is True
    assert [acc.ig_handle for acc in top_3] == ["vet_dos", "vet_tres", "vet_uno"]
    assert [acc.followers_count for acc in top_3] == [5400, 3100, 1200]

    app_events = [r["event"] for r in _read_jsonl(logs_dir / "app.log")]
    assert "discovery_cutoff_timer_started" in app_events
    assert "discovery_early_cutoff_triggered" in app_events

    error_events = [r["event"] for r in _read_jsonl(logs_dir / "errors.log")]
    assert "discovery_early_cutoff_triggered" in error_events


def test_discovery_finishes_naturally_without_abort_before_cutoff() -> None:
    profiles = [
        {"username": "vet_a", "fullName": "Vet A", "isPrivate": False, "followersCount": 2000},
        {"username": "vet_b", "fullName": "Vet B", "isPrivate": False, "followersCount": 1000},
    ]

    class FastApifyClient:
        def __init__(self) -> None:
            self.poll_calls = 0
            self.aborted = False

        def actor(self, actor_id: str) -> Any:
            class _Actor:
                def start(self, *, run_input: dict[str, Any], **_: Any) -> dict[str, Any]:
                    return {"id": "run_fast", "status": "RUNNING", "defaultDatasetId": "ds_fast"}

            return _Actor()

        def run(self, run_id: str) -> Any:
            parent = self

            class _Run:
                def get(self) -> dict[str, Any]:
                    parent.poll_calls += 1
                    status = "SUCCEEDED" if parent.poll_calls >= 2 else "RUNNING"
                    return {"id": run_id, "status": status, "defaultDatasetId": "ds_fast"}

                def abort(self, *, gracefully: bool | None = None) -> dict[str, Any]:
                    parent.aborted = True
                    return {"id": run_id, "status": "ABORTED"}

            return _Run()

        def dataset(self, dataset_id: str) -> Any:
            class _Dataset:
                def get(self) -> dict[str, Any]:
                    return {"id": dataset_id, "itemCount": len(profiles), "cleanItemCount": len(profiles)}

                def iterate_items(self) -> list[dict[str, Any]]:
                    return list(profiles)

            return _Dataset()

    fast_client = FastApifyClient()
    scraper = ApifyInstagramScraper(
        top_competitors=3,
        discovery_search_limit=15,
        discovery_min_profiles=1,
        discovery_cutoff_seconds=30.0,
        discovery_poll_interval_seconds=0.01,
        client=fast_client,
    )

    result = scraper.discover_top_competitors("veterinaria", "Valparaíso")
    assert fast_client.aborted is False
    assert [acc.ig_handle for acc in result] == ["vet_a", "vet_b"]

