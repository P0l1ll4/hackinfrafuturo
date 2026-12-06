"""Pruebas completas del dominio Google Maps (categorías, PII, rachas, TTL 7d, 24h, delta, API)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from app.core.logging import configure_logging
from app.main import app
from app.modules.gmaps.apify_client import (
    PLACES_ACTOR_ID,
    REVIEWS_ACTOR_ID,
    GmapsApifyCollector,
)
from app.modules.gmaps.normalizer import (
    flag_suspicious_bursts,
    haversine_meters,
    is_matching_category,
    mask_pii,
    normalize_review,
)
from app.modules.gmaps.schemas import (
    GmapsAnalyzeRequest,
    GmapsManualRefreshRequest,
    RefreshJob,
)
from app.modules.gmaps.service import (
    GmapsService,
    fail_interrupted_gmaps_jobs,
    get_gmaps_service,
)
from app.modules.gmaps.storage import GmapsStorage


@dataclass
class FakeRun:
    status: str
    default_dataset_id: str


class FakeGmapsApifyClient:
    def __init__(
        self,
        *,
        places_items: list[dict[str, Any]],
        reviews_items: list[dict[str, Any]],
    ) -> None:
        self.places_items = places_items
        self.reviews_items = reviews_items
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def actor(self, actor_id: str) -> Any:
        parent = self

        class _Actor:
            def call(self, *, run_input: dict[str, Any], **_: Any) -> FakeRun:
                parent.calls.append((actor_id, run_input))
                return FakeRun(status="SUCCEEDED", default_dataset_id=f"ds_{actor_id}")

        return _Actor()

    def dataset(self, dataset_id: str) -> Any:
        parent = self

        class _Dataset:
            def iterate_items(self) -> list[dict[str, Any]]:
                if dataset_id == f"ds_{PLACES_ACTOR_ID}":
                    return list(parent.places_items)
                if dataset_id == f"ds_{REVIEWS_ACTOR_ID}":
                    return list(parent.reviews_items)
                return []

        return _Dataset()


def _sample_places() -> list[dict[str, Any]]:
    return [
        # Falso positivo que debe ser filtrado (tienda de mascotas, no clínica veterinaria)
        {
            "placeId": "place_petshop_fake",
            "title": "Mundo Mascotas Pet Shop",
            "categories": ["Tienda de mascotas", "Alimento para mascotas"],
            "totalScore": 4.9,
            "reviewsCount": 200,
            "imagesCount": 120,
            "url": "https://www.google.com/maps/place/petshop",
        },
        # Cliente propio (para probar comparación de perfil: 4 fotos vs promedio 80)
        {
            "placeId": "place_client_1",
            "title": "Clínica Veterinaria Cerro Alegre",
            "categories": ["Veterinario", "Clínica veterinaria"],
            "totalScore": 4.4,
            "reviewsCount": 12,
            "imagesCount": 4,
            "location": {"lat": -33.044, "lng": -71.628},
            "openingHours": [],
            "website": None,
            "url": "https://www.google.com/maps/place/cerro-alegre",
        },
        # Competidor 1
        {
            "placeId": "place_comp_1",
            "title": "Valparaíso Pet Clinic",
            "categories": ["Clínica veterinaria"],
            "totalScore": 4.8,
            "reviewsCount": 90,
            "imagesCount": 100,
            "location": {"lat": -33.046, "lng": -71.612},
            "openingHours": [{"day": "Lunes", "hours": "09:00–21:00"}],
            "website": "https://valparaisopetclinic.cl",
            "additionalInfo": {"Accesibilidad": [{"Entrada accesible": True}]},
            "url": "https://www.google.com/maps/place/valpo-pet",
        },
        # Competidor 2
        {
            "placeId": "place_comp_2",
            "title": "Hospital de Animales Barón",
            "categories": ["Hospital de animales"],
            "totalScore": 4.6,
            "reviewsCount": 70,
            "imagesCount": 60,
            "location": {"lat": -33.041, "lng": -71.605},
            "openingHours": [{"day": "Lunes", "hours": "09:00–19:00"}],
            "website": "https://vetbaron.cl",
            "url": "https://www.google.com/maps/place/baron-vet",
        },
    ]


def _sample_reviews(now: datetime) -> list[dict[str, Any]]:
    recent_1 = (now - timedelta(days=5)).strftime("%Y-%m-%dT12:00:00Z")
    recent_2 = (now - timedelta(days=20)).strftime("%Y-%m-%dT15:00:00Z")
    reply_1 = (now - timedelta(days=4)).strftime("%Y-%m-%dT12:00:00Z")
    too_old = (now - timedelta(days=800)).strftime("%Y-%m-%dT10:00:00Z")  # > 24 meses

    return [
        {
            "reviewId": "rev_c1_1",
            "placeId": "place_comp_1",
            "name": "Juan Autor Privado",  # NO debe guardarse nunca
            "reviewerUrl": "https://maps.google.com/contrib/999",
            "stars": 5,
            "text": "Excelente atención, la doctora Paula fue un amor. Mi fono +56 9 8140 5393.",
            "originalLanguage": "es",
            "publishedAtDate": recent_1,
            "responseFromOwnerText": "¡Muchas gracias! Te esperamos en Valparaíso Pet Clinic.",
            "responseFromOwnerDate": reply_1,
        },
        {
            "reviewId": "rev_c1_old",
            "placeId": "place_comp_1",
            "stars": 4,
            "text": "Reseña de hace más de 24 meses que debe quedar fuera de la ventana.",
            "publishedAtDate": too_old,
        },
        {
            "reviewId": "rev_c2_1",
            "placeId": "place_comp_2",
            "stars": 3,
            "text": "Buen servicio del Dr. Juan Pérez pero mucha espera en urgencias.",
            "publishedAtDate": recent_2,
        },
    ]


def test_category_classification_filters_false_positives() -> None:
    assert is_matching_category("veterinaria", ["Veterinario"]) is True
    assert is_matching_category("veterinaria", ["Hospital de animales"]) is True
    assert is_matching_category("veterinaria", ["Clínica veterinaria"]) is True
    assert is_matching_category("veterinaria", ["Tienda de mascotas", "Pet shop"]) is False
    assert is_matching_category("veterinaria", ["Peluquería canina"]) is False


def test_pii_masking_and_review_has_no_author() -> None:
    masked = mask_pii(
        "La doctora Paula fue un amor, el Dr. Juan Pérez explicó todo. "
        "Escribir a test@correo.cl o al +56 9 8140 5393, RUT 12.345.678-9."
    )
    assert "Paula" not in masked
    assert "Juan Pérez" not in masked
    assert "test@correo.cl" not in masked
    assert "8140 5393" not in masked
    assert "12.345.678-9" not in masked
    assert "[NOMBRE]" in masked and "[EMAIL]" in masked and "[TELEFONO]" in masked and "[RUT]" in masked

    # No debe enmascarar nombres de clínicas/ciudades y debe limpiar <br>
    assert mask_pii("Clínica Veterinaria Valparaíso es excelente") == "Clínica Veterinaria Valparaíso es excelente"
    assert (
        mask_pii("Hospital Clínico Veterinario Peñuelas.<br><br>Gracias!")
        == "Hospital Clínico Veterinario Peñuelas.\n\nGracias!"
    )

    review = normalize_review(
        {
            "reviewId": "r1",
            "name": "Autor Secreto",
            "stars": 5,
            "text": "Atendido por Camila en urgencias.",
            "publishedAtDate": "2026-11-01T10:00:00Z",
        },
        place_id="p1",
    )
    dumped = review.model_dump()
    assert "author" not in dumped and "name" not in dumped and "reviewer_url" not in dumped
    assert "Camila" not in review.text


def test_suspicious_burst_detection() -> None:
    base = datetime(2026, 11, 10, 12, 0, 0, tzinfo=UTC)
    burst_reviews = [
        normalize_review(
            {
                "reviewId": f"burst_{i}",
                "stars": 5,
                "text": "Excelente!",
                "publishedAtDate": (base + timedelta(hours=i * 6)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            },
            place_id="p_sus",
        )
        for i in range(6)
    ]
    organic = [
        normalize_review(
            {
                "reviewId": f"org_{i}",
                "stars": 4,
                "text": "Normal",
                "publishedAtDate": (base - timedelta(days=30 * (i + 1))).strftime("%Y-%m-%dT%H:%M:%SZ"),
            },
            place_id="p_sus",
        )
        for i in range(4)
    ]

    flagged, count, alert = flag_suspicious_bursts([*burst_reviews, *organic])
    assert count == 6
    assert alert is not None and "Racha sospechosa" in alert
    assert sum(1 for r in flagged if r.suspicious_burst_flagged) == 6

    _, clean_count, clean_alert = flag_suspicious_bursts(organic)
    assert clean_count == 0 and clean_alert is None


def test_haversine_distance() -> None:
    dist = haversine_meters(-33.044, -71.628, -33.046, -71.612)
    assert dist is not None and 1000 < dist < 2000


async def test_gmaps_full_lifecycle_ttl_cooldown_delta_and_benchmarks(tmp_path: Path) -> None:
    configure_logging(tmp_path / "data" / "logs", emit_stderr=False)
    storage = GmapsStorage(tmp_path / "data" / "gmaps", base_dir=tmp_path)
    current_now = datetime(2026, 12, 6, 10, 0, 0, tzinfo=UTC)
    fake_apify = FakeGmapsApifyClient(
        places_items=_sample_places(),
        reviews_items=_sample_reviews(current_now),
    )

    service = GmapsService(
        storage,
        place_ttl_days=7,
        manual_cooldown_hours=24,
        review_window_months=24,
        delta_known_streak_cutoff=5,
        collector_factory=lambda: GmapsApifyCollector(client=fake_apify),
        now_provider=lambda: current_now,
    )

    # 1. Primera ejecución: descubre (filtra petshop), baja reseñas < 24m, enmascara PII y compara perfil.
    res = await service.analyze_competitors(
        GmapsAnalyzeRequest(
            pyme_type="veterinaria",
            city="Valparaíso, Chile",
            client_name="Clínica Veterinaria Cerro Alegre",
            max_competitors=5,
            max_reviews_per_place=50,
        )
    )
    assert res.client is not None
    assert res.client.place_id == "place_client_1"
    assert res.client_benchmark is not None
    assert [c.place.place_id for c in res.competitors] == ["place_comp_1", "place_comp_2"]
    assert all(c.place.place_id != "place_petshop_fake" for c in res.competitors)
    assert res.competitors[0].distance_meters is not None
    assert res.competitors[0].place.maps_rank_position == 3  # posición real de Maps conservada

    # Ventana de 24 meses excluyó rev_c1_old
    review_ids = {r.review_id for r in res.reviews}
    assert review_ids == {"rev_c1_1", "rev_c2_1"}
    assert all("Paula" not in r.text and "Juan Pérez" not in r.text for r in res.reviews)

    # Brecha de fotos accionable (promedio 80 vs cliente 4)
    assert any("80 fotos" in h and "4" in h for h in res.summary.profile_gap_highlights)

    calls_after_first = len(fake_apify.calls)
    assert calls_after_first == 2  # 1 places + 1 reviews

    # 2. Segunda consulta dentro del TTL de 7 días -> Cache Hit ($0 Apify)
    current_now = current_now + timedelta(days=3)
    res_hit = await service.analyze_competitors(
        GmapsAnalyzeRequest(
            pyme_type="veterinaria",
            city="Valparaíso, Chile",
            client_name="Clínica Veterinaria Cerro Alegre",
            max_competitors=2,
        )
    )
    assert len(fake_apify.calls) == calls_after_first
    assert res_hit.cache_stats.places_cache_hit == 2

    # 3. Refresco manual a las 6 horas de sync -> bloqueado por cooldown de 24 h
    current_now = datetime(2026, 12, 6, 16, 0, 0, tzinfo=UTC)
    cooldown_res = await service.manual_refresh(
        GmapsManualRefreshRequest(client_id=res.client.client_id)
    )
    assert len(cooldown_res.refreshed_place_ids) == 0
    assert set(cooldown_res.cooldown_skipped_place_ids) == {
        "place_client_1",
        "place_comp_1",
        "place_comp_2",
    }

    # 4. Refresco manual tras 26 horas con el mismo reviews_count -> optimización delta lo salta
    current_now = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    delta_skip_res = await service.manual_refresh(
        GmapsManualRefreshRequest(client_id=res.client.client_id)
    )
    assert len(delta_skip_res.refreshed_place_ids) == 0
    assert len(delta_skip_res.delta_skipped_place_ids) == 3

    # 5. Tras 9 días (TTL vencido) con nuevas reseñas -> planificador detecta locales vencidos y refresca delta
    current_now = datetime(2026, 12, 16, 12, 0, 0, tzinfo=UTC)
    due = await service.list_due_places_for_weekday(res.client.refresh_weekday, now=current_now)
    assert len(due) == 3

    # Simular que place_comp_1 subió de 90 a 91 reseñas y editar rev_c1_1
    updated_places = _sample_places()
    updated_places[2]["reviewsCount"] = 91
    fake_apify.places_items = updated_places
    fake_apify.reviews_items = [
        {
            "reviewId": "rev_c1_new",
            "placeId": "place_comp_1",
            "stars": 5,
            "text": "Nueva reseña fresca esta semana.",
            "publishedAtDate": (current_now - timedelta(days=1)).strftime("%Y-%m-%dT10:00:00Z"),
        },
        {
            "reviewId": "rev_c1_1",
            "placeId": "place_comp_1",
            "stars": 5,
            "text": "Texto editado por el cliente.",
            "publishedAtDate": (datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)).strftime(
                "%Y-%m-%dT12:00:00Z"
            ),
            "editedAtDate": (current_now - timedelta(days=2)).strftime("%Y-%m-%dT10:00:00Z"),
        },
    ]

    refreshed = await service.analyze_competitors(
        GmapsAnalyzeRequest(
            pyme_type="veterinaria",
            city="Valparaíso, Chile",
            client_name="Clínica Veterinaria Cerro Alegre",
            max_competitors=2,
        )
    )
    assert refreshed.cache_stats.places_synced == 1  # solo place_comp_1 cambió reviewsCount
    assert refreshed.cache_stats.places_delta_skipped == 2  # client + comp_2 sin cambios
    assert "rev_c1_new" in {r.review_id for r in refreshed.reviews}
    edited_rev = next(r for r in refreshed.reviews if r.review_id == "rev_c1_1")
    assert edited_rev.text == "Texto editado por el cliente."
    assert edited_rev.first_seen_at == "2026-12-06T10:00:00Z"  # preservó first_seen_at!


async def test_interrupted_jobs_recovery(tmp_path: Path) -> None:
    storage = GmapsStorage(tmp_path / "data" / "gmaps", base_dir=tmp_path)
    storage.upsert_job(RefreshJob(job_type="discovery", status="running"))
    storage.upsert_job(RefreshJob(job_type="discovery", status="completed"))
    assert await fail_interrupted_gmaps_jobs(storage) == 1
    statuses = {j.status for j in storage.list_jobs()}
    assert statuses == {"failed", "completed"}


def test_gmaps_http_routes(tmp_path: Path) -> None:
    storage = GmapsStorage(tmp_path / "data" / "gmaps", base_dir=tmp_path)
    now = datetime(2026, 12, 6, 10, 0, 0, tzinfo=UTC)
    fake_apify = FakeGmapsApifyClient(
        places_items=_sample_places(),
        reviews_items=_sample_reviews(now),
    )
    service = GmapsService(
        storage,
        collector_factory=lambda: GmapsApifyCollector(client=fake_apify),
        now_provider=lambda: now,
    )

    app.dependency_overrides[get_gmaps_service] = lambda: service
    try:
        client = TestClient(app)

        analyze_res = client.post(
            "/api/v1/gmaps/analyze",
            json={"pyme_type": "veterinaria", "city": "Valparaíso, Chile", "max_competitors": 2},
        )
        assert analyze_res.status_code == 200
        assert analyze_res.json()["summary"]["total_competitors"] == 2

        assert client.get("/api/v1/gmaps/clients").status_code == 200
        assert len(client.get("/api/v1/gmaps/places").json()) >= 2

        rev_res = client.get("/api/v1/gmaps/places/place_comp_1/reviews")
        assert rev_res.status_code == 200
        assert len(rev_res.json()) == 1

        assert client.get("/api/v1/gmaps/places/no_existe/reviews").status_code == 404
    finally:
        app.dependency_overrides.clear()


def test_is_same_business_accepts_longer_maps_names() -> None:
    from app.modules.gmaps.normalizer import is_same_business

    long_name = "Clínica Veterinaria Sebanic Mascotas - Sucursal Rancagua"
    assert is_same_business("Sebanic mascotas", long_name, "veterinaria y peluquería")
    assert is_same_business("Bigotitos", "Bigotitos Clínica Veterinaria", "veterinaria")
    # Solo palabras del rubro, u otro negocio: no es la pyme cliente.
    assert not is_same_business("Veterinaria", "Bigotitos Clínica Veterinaria", "veterinaria")
    assert not is_same_business("Sebanic mascotas", "ZooMundo", "veterinaria")
