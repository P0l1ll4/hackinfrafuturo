"""Pruebas unitarias e integración del Worker ETL automático Top 3 y logs estructurados."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest

from worker.apify_client_wrapper import (
    PROFILE_ACTOR_ID,
    SEARCH_ACTOR_ID,
    ApifyInstagramScraper,
    ApifyScraperError,
    CompetitorDiscoveryError,
)
from worker.file_storage import (
    get_cache_index_path,
    get_dataset_path,
    read_cache_index,
)
from worker.main import run_worker
from worker.media_downloader import MediaDownloader
from worker.normalizer import (
    POST_ACTOR_ID,
    REEL_ACTOR_ID,
    build_cache_key,
    normalize_metrics,
    normalize_post_type,
    normalize_timestamp,
    slugify,
    validate_dataset_v1,
)

# Imagen JPEG mínima válida (1x1 px) con cabeceras SOI (FFD8) y EOI (FFD9).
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
    """Simula el modelo Pydantic `Run` de apify-client v3."""

    status: str
    default_dataset_id: str
    status_message: str | None = None


class FakeActorClient:
    def __init__(self, actor_id: str, parent: FakeApifyClient) -> None:
        self.actor_id = actor_id
        self.parent = parent

    def call(self, *, run_input: dict[str, Any]) -> Any:
        self.parent.calls.append((self.actor_id, run_input))
        if self.parent.fail_actor == self.actor_id:
            raise RuntimeError("Apify quota exceeded")
        dataset_id = f"ds_{self.actor_id.replace('/', '_')}"
        return FakeRunModel(status="SUCCEEDED", default_dataset_id=dataset_id)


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
    ) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.fail_actor = fail_actor
        self._datasets = {
            f"ds_{SEARCH_ACTOR_ID.replace('/', '_')}": search_items or [],
            f"ds_{PROFILE_ACTOR_ID.replace('/', '_')}": profile_items or [],
            f"ds_{POST_ACTOR_ID.replace('/', '_')}": post_items or [],
            f"ds_{REEL_ACTOR_ID.replace('/', '_')}": reel_items or [],
        }

    def actor(self, actor_id: str) -> FakeActorClient:
        return FakeActorClient(actor_id, self)

    def dataset(self, dataset_id: str) -> FakeDatasetClient:
        return FakeDatasetClient(self._datasets.get(dataset_id, []))


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def test_slugify_and_cache_key_rules() -> None:
    assert slugify("Viña del Mar") == "vina_del_mar"
    assert slugify("  Veterinaria  ") == "veterinaria"
    assert slugify("Café & Panadería") == "cafe_panaderia"
    assert build_cache_key("veterinaria", "Santiago") == "veterinaria__santiago"
    assert build_cache_key("Clínica Dental", "Viña del Mar") == "clinica_dental__vina_del_mar"

    with pytest.raises(ValueError):
        slugify("   !!!   ")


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
def test_normalize_post_type_strict(
    raw_item: dict[str, Any],
    actor: str,
    expected: str,
) -> None:
    assert normalize_post_type(raw_item, actor) == expected


def test_normalize_metrics_null_safe_and_ratios() -> None:
    metrics = normalize_metrics(
        {
            "likesCount": 450,
            "commentsCount": 32,
            "sharesCount": 115,
            "videoPlayCount": 8200,
        }
    )
    assert metrics == {
        "likes": 450,
        "comments": 32,
        "shares": 115,
        "views": 8200,
        "comment_to_like_ratio": 0.0711,
        "share_rate": 0.014,
    }

    null_metrics = normalize_metrics(
        {
            "likesCount": -1,
            "commentsCount": None,
            "sharesCount": None,
            "videoViewCount": None,
        }
    )
    assert null_metrics == {
        "likes": 0,
        "comments": 0,
        "shares": 0,
        "views": 0,
        "comment_to_like_ratio": 0.0,
        "share_rate": 0.0,
    }


def test_normalize_timestamp_to_iso_utc() -> None:
    assert normalize_timestamp("2026-12-01T12:30:00-03:00") == "2026-12-01T15:30:00Z"
    assert normalize_timestamp("2026-12-01T15:30:00Z") == "2026-12-01T15:30:00Z"
    assert normalize_timestamp(1796139000) == "2026-12-01T15:30:00Z"
    assert normalize_timestamp(1796139000000) == "2026-12-01T15:30:00Z"


def test_discovery_ranks_strict_top_3_filters_private_and_enriches_missing_followers() -> None:
    fake_client = FakeApifyClient(
        search_items=[
            {"username": "vet_privada", "fullName": "Vet Privada", "isPrivate": True, "followersCount": 999999},
            {"username": "vet_pequena", "fullName": "Vet Pequeña", "isPrivate": False, "followersCount": 1200},
            {"username": "vet_mediana", "fullName": "Vet Mediana", "isPrivate": False, "followersCount": 8500},
            {"username": "vet_sin_datos", "fullName": "Vet Sin Datos", "isPrivate": False},
            {"username": "vet_gigante", "fullName": "Vet Gigante", "isPrivate": False, "followersCount": 42000},
            {"username": "vet_cuarta", "fullName": "Vet Cuarta", "isPrivate": False, "followersCount": 5000},
        ],
        profile_items=[
            {"username": "vet_sin_datos", "fullName": "Clínica Vet Top 2", "private": False, "followersCount": 19500},
        ],
    )

    scraper = ApifyInstagramScraper(
        max_posts_per_profile=10,
        top_competitors=3,
        discovery_search_limit=15,
        client=fake_client,
    )

    top_3 = scraper.discover_top_competitors("veterinaria", "Santiago")
    assert [acc.ig_handle for acc in top_3] == ["vet_gigante", "vet_sin_datos", "vet_mediana"]
    assert [acc.followers_count for acc in top_3] == [42000, 19500, 8500]
    assert top_3[1].name == "Clínica Vet Top 2"

    # Solo debió consultar profile-scraper para el candidato sin followersCount
    assert fake_client.calls[0][0] == SEARCH_ACTOR_ID
    assert fake_client.calls[0][1] == {
        "search": "veterinaria Santiago",
        "searchType": "user",
        "searchLimit": 15,
    }
    assert fake_client.calls[1][0] == PROFILE_ACTOR_ID
    assert fake_client.calls[1][1]["usernames"] == ["vet_sin_datos"]

    # No permite top > 3
    with pytest.raises(ValueError):
        ApifyInstagramScraper(top_competitors=4, client=fake_client)


def test_worker_full_automatic_top_3_etl_and_logs(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    fixed_now = datetime(2026, 12, 6, 3, 0, 0, tzinfo=timezone.utc)

    fake_client = FakeApifyClient(
        search_items=[
            {"username": "vet_top1", "fullName": "Vet Top 1", "isPrivate": False, "followersCount": 25000},
            {"username": "vet_top2", "fullName": "Vet Top 2", "isPrivate": False, "followersCount": 14000},
            {"username": "vet_top3", "fullName": "Vet Top 3", "isPrivate": False, "followersCount": 9000},
            {"username": "vet_top4_ignorado", "fullName": "Vet 4", "isPrivate": False, "followersCount": 3000},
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
    )

    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            200,
            content=MINIMAL_VALID_JPEG,
            headers={"content-type": "image/jpeg"},
        )
    )
    http_client = httpx.Client(transport=transport)

    scraper = ApifyInstagramScraper(max_posts_per_profile=10, client=fake_client)
    downloader = MediaDownloader(
        data_dir=data_dir,
        base_dir=tmp_path,
        http_client=http_client,
    )

    try:
        result = run_worker(
            pyme_type="veterinaria",
            city="Santiago",
            data_dir=data_dir,
            base_dir=tmp_path,
            ttl_days=30,
            max_posts_per_profile=10,
            scraper=scraper,
            downloader=downloader,
            now=fixed_now,
        )
    finally:
        http_client.close()

    assert result["status"] == "ready"
    assert result["cache_key"] == "veterinaria__santiago"
    assert result["file_path"] == "data/datasets/veterinaria__santiago.json"

    # Confirmar que Apify posts/reels solo recibió el Top 3 (y con límite 10 sin comentarios)
    posts_call = next(call for call in fake_client.calls if call[0] == POST_ACTOR_ID)
    assert posts_call[1]["resultsType"] == "posts"
    assert posts_call[1]["resultsLimit"] == 10
    assert posts_call[1]["directUrls"] == [
        "https://www.instagram.com/vet_top1/",
        "https://www.instagram.com/vet_top2/",
        "https://www.instagram.com/vet_top3/",
    ]

    dataset_file = get_dataset_path(data_dir, "veterinaria__santiago")
    assert dataset_file.exists()
    assert not dataset_file.with_name("veterinaria__santiago.json.tmp").exists()

    dataset = json.loads(dataset_file.read_text(encoding="utf-8"))
    validate_dataset_v1(dataset)

    assert dataset["metadata"]["total_businesses"] == 3
    assert dataset["metadata"]["total_posts"] == 2
    assert [b["ig_handle"] for b in dataset["businesses"]] == ["vet_top1", "vet_top2", "vet_top3"]
    assert [b["followers_count"] for b in dataset["businesses"]] == [25000, 14000, 9000]

    reel_post = dataset["businesses"][0]["posts"][0]
    assert "latestComments" not in reel_post
    assert reel_post["source_actor"] == REEL_ACTOR_ID
    assert reel_post["type"] == "reel"
    assert reel_post["metrics"] == {
        "likes": 450,
        "comments": 32,
        "shares": 115,
        "views": 8200,
        "comment_to_like_ratio": 0.0711,
        "share_rate": 0.014,
    }

    # Confirmar imágenes locales descargadas
    img_path = tmp_path / reel_post["local_media_path"]
    assert img_path.exists()
    assert img_path.read_bytes().startswith(b"\xff\xd8\xff")

    # Confirmar cache_index.json (+30 días)
    index = read_cache_index(data_dir)
    entry = index["veterinaria__santiago"]
    assert entry["status"] == "ready"
    assert entry["expires_at"] == (fixed_now + timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert get_cache_index_path(data_dir).exists()

    # Confirmar logs estructurados generados en data/logs/worker.log
    worker_log = data_dir / "logs" / "worker.log"
    assert worker_log.exists()
    events = [record["event"] for record in _read_jsonl(worker_log)]
    assert "worker_started" in events
    assert "discovery_completed" in events
    assert "worker_completed" in events


def test_worker_logs_errors_and_marks_failed_when_discovery_returns_empty(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    fake_client = FakeApifyClient(search_items=[])
    scraper = ApifyInstagramScraper(max_posts_per_profile=10, client=fake_client)

    with pytest.raises(CompetitorDiscoveryError):
        run_worker(
            pyme_type="veterinaria",
            city="Santiago",
            data_dir=data_dir,
            base_dir=tmp_path,
            scraper=scraper,
        )

    index = read_cache_index(data_dir)
    assert index["veterinaria__santiago"]["status"] == "failed"

    # Confirmar registro de error en data/logs/errors.log con stacktrace
    errors_log = data_dir / "logs" / "errors.log"
    assert errors_log.exists()
    error_records = _read_jsonl(errors_log)
    assert any(r["event"] == "discovery_no_candidates" and r["level"] == "ERROR" for r in error_records)
    assert any(
        r["event"] == "worker_failed" and r["error"]["type"] == "CompetitorDiscoveryError"
        for r in error_records
    )


def test_worker_marks_failed_on_apify_error_and_logs_traceback(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    fake_client = FakeApifyClient(fail_actor=SEARCH_ACTOR_ID)
    scraper = ApifyInstagramScraper(max_posts_per_profile=10, client=fake_client)

    with pytest.raises(ApifyScraperError):
        run_worker(
            pyme_type="veterinaria",
            city="Santiago",
            data_dir=data_dir,
            base_dir=tmp_path,
            scraper=scraper,
        )

    index = read_cache_index(data_dir)
    assert index["veterinaria__santiago"]["status"] == "failed"
    assert not get_dataset_path(data_dir, "veterinaria__santiago").exists()

    errors_log = data_dir / "logs" / "errors.log"
    error_records = _read_jsonl(errors_log)
    assert any(r["event"] == "apify_actor_failed" for r in error_records)
    assert any(r["event"] == "worker_failed" and "traceback" in r.get("error", {}) for r in error_records)
