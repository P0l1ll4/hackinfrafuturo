"""Persistencia atómica en colecciones JSON para Google Maps (lista para PostgreSQL)."""

from __future__ import annotations

import contextlib
import json
import os
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any

from app.core.config import get_settings
from app.modules.gmaps.normalizer import normalize_iso_utc, parse_iso_utc
from app.modules.gmaps.schemas import (
    Client,
    ClientCompetitor,
    PlaceProfile,
    RefreshJob,
    Review,
    utc_now_iso,
)

API_ROOT = Path(__file__).resolve().parents[4]
GMAPS_LOCK_FILENAME = ".gmaps.lock"
COLLECTIONS = ("clients", "client_competitors", "places", "reviews", "jobs")


def _atomic_write_json(target_path: Path, payload: Any) -> None:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target_path.with_name(f"{target_path.name}.tmp")
    serialized = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"

    try:
        with tmp_path.open("w", encoding="utf-8") as handle:
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target_path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise


class GmapsStorage:
    """Repositorio JSON atómico con claves idénticas al esquema relacional del plan."""

    def __init__(self, data_dir: Path, *, base_dir: Path | None = None) -> None:
        self.base_dir = (base_dir or API_ROOT).resolve()
        self.data_dir = (
            data_dir if data_dir.is_absolute() else (self.base_dir / data_dir)
        ).resolve()

    def ensure_directories(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)

    def _collection_path(self, name: str) -> Path:
        if name not in COLLECTIONS:
            raise ValueError(f"Colección GMaps desconocida: {name!r}")
        return self.data_dir / f"{name}.json"

    @contextmanager
    def lock(
        self,
        *,
        timeout_seconds: float = 10.0,
        stale_seconds: float = 30.0,
        poll_interval: float = 0.05,
    ) -> Iterator[None]:
        self.ensure_directories()
        lock_path = self.data_dir / GMAPS_LOCK_FILENAME
        deadline = time.monotonic() + timeout_seconds

        while True:
            try:
                fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                try:
                    os.write(fd, f"{os.getpid()}\n".encode("ascii"))
                finally:
                    os.close(fd)
                break
            except FileExistsError:
                try:
                    if time.time() - lock_path.stat().st_mtime > stale_seconds:
                        lock_path.unlink(missing_ok=True)
                        continue
                except FileNotFoundError:
                    continue
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"Timeout adquiriendo lock de GMaps: {lock_path}") from None
                time.sleep(poll_interval)

        try:
            yield
        finally:
            with contextlib.suppress(OSError):
                lock_path.unlink(missing_ok=True)

    def _read_unlocked(self, collection: str) -> dict[str, dict[str, Any]]:
        path = self._collection_path(collection)
        if not path.exists():
            return {}
        content = path.read_text(encoding="utf-8").strip()
        if not content:
            return {}
        parsed = json.loads(content)
        if not isinstance(parsed, dict):
            raise ValueError(f"Colección GMaps corrupta: {path}")
        return parsed

    def _write_unlocked(self, collection: str, data: dict[str, dict[str, Any]]) -> None:
        _atomic_write_json(self._collection_path(collection), data)

    # ---------- Clients ----------

    def upsert_client(self, client: Client) -> Client:
        with self.lock():
            data = self._read_unlocked("clients")
            data[client.client_id] = client.model_dump(mode="json")
            self._write_unlocked("clients", data)
        return client

    def list_clients(self) -> list[Client]:
        with self.lock():
            data = self._read_unlocked("clients")
        return [Client.model_validate(item) for item in data.values()]

    def get_client(self, client_id: str) -> Client | None:
        with self.lock():
            record = self._read_unlocked("clients").get(client_id)
        return Client.model_validate(record) if record else None

    # ---------- ClientCompetitors ----------

    def upsert_client_competitors(self, links: Sequence[ClientCompetitor]) -> None:
        if not links:
            return
        with self.lock():
            data = self._read_unlocked("client_competitors")
            for link in links:
                key = f"{link.client_id}__{link.place_id}"
                data[key] = link.model_dump(mode="json")
            self._write_unlocked("client_competitors", data)

    def list_client_competitors(self, client_id: str) -> list[ClientCompetitor]:
        with self.lock():
            data = self._read_unlocked("client_competitors")
        return [
            ClientCompetitor.model_validate(item)
            for item in data.values()
            if item.get("client_id") == client_id and item.get("active", True)
        ]

    # ---------- Places ----------

    def upsert_place(self, place: PlaceProfile) -> PlaceProfile:
        with self.lock():
            data = self._read_unlocked("places")
            existing = data.get(place.place_id)
            merged = place.model_dump(mode="json")
            if isinstance(existing, dict):
                # Conservar marcas de sincronización y el ranking por rubro si no se
                # sobreescriben explícitamente (la búsqueda por nombre no trae ranking).
                for field in (
                    "last_synced_at",
                    "last_manual_refresh_at",
                    "last_reviews_count_synced",
                    "maps_rank_position",
                ):
                    if merged.get(field) is None and existing.get(field) is not None:
                        merged[field] = existing[field]
            data[place.place_id] = merged
            self._write_unlocked("places", data)
        return PlaceProfile.model_validate(merged)

    def get_place(self, place_id: str) -> PlaceProfile | None:
        with self.lock():
            record = self._read_unlocked("places").get(place_id)
        return PlaceProfile.model_validate(record) if record else None

    def list_places(self) -> list[PlaceProfile]:
        with self.lock():
            data = self._read_unlocked("places")
        return [PlaceProfile.model_validate(item) for item in data.values()]

    # ---------- Reviews (UPSERT + ventana de 24 meses) ----------

    def upsert_reviews(
        self,
        reviews: Sequence[Review],
        *,
        known_streak_cutoff: int | None = None,
    ) -> int:
        """UPSERT por `review_id` preservando `first_seen_at` y aplicando corte delta opcional."""
        if not reviews:
            return 0
        with self.lock():
            data = self._read_unlocked("reviews")
            upserted = 0
            known_streak = 0

            for review in reviews:
                existing = data.get(review.review_id)
                if isinstance(existing, dict):
                    known_streak += 1
                    # Absorbe reseñas editadas y nuevas respuestas del dueño preservando first_seen.
                    merged = review.model_dump(mode="json")
                    merged["first_seen_at"] = existing.get("first_seen_at", review.first_seen_at)
                    changed = (
                        existing.get("text") != merged["text"]
                        or existing.get("stars") != merged["stars"]
                        or existing.get("owner_response") != merged["owner_response"]
                        or existing.get("edited_at") != merged["edited_at"]
                    )
                    data[review.review_id] = merged
                    if changed:
                        upserted += 1
                    if known_streak_cutoff is not None and known_streak >= known_streak_cutoff:
                        break
                else:
                    known_streak = 0
                    data[review.review_id] = review.model_dump(mode="json")
                    upserted += 1

            self._write_unlocked("reviews", data)
            return upserted

    def list_reviews(self, place_ids: Sequence[str] | None = None) -> list[Review]:
        allowed = set(place_ids) if place_ids is not None else None
        with self.lock():
            data = self._read_unlocked("reviews")
        items = [
            Review.model_validate(item)
            for item in data.values()
            if allowed is None or item.get("place_id") in allowed
        ]
        return sorted(items, key=lambda r: r.published_at, reverse=True)

    def prune_reviews_before(self, cutoff: datetime) -> int:
        """Elimina reseñas fuera de la ventana de 24 meses (minimización de datos personales)."""
        cutoff_utc = cutoff.astimezone(UTC)
        with self.lock():
            data = self._read_unlocked("reviews")
            keep: dict[str, dict[str, Any]] = {}
            removed = 0
            for review_id, item in data.items():
                pub = parse_iso_utc(item.get("published_at"))
                if pub is not None and pub < cutoff_utc:
                    removed += 1
                else:
                    keep[review_id] = item
            if removed:
                self._write_unlocked("reviews", keep)
            return removed

    # ---------- Jobs ----------

    def upsert_job(self, job: RefreshJob) -> RefreshJob:
        with self.lock():
            data = self._read_unlocked("jobs")
            data[job.id] = job.model_dump(mode="json")
            self._write_unlocked("jobs", data)
        return job

    def list_jobs(self) -> list[RefreshJob]:
        with self.lock():
            data = self._read_unlocked("jobs")
        return [RefreshJob.model_validate(item) for item in data.values()]

    def fail_interrupted_jobs(self) -> int:
        """Al arrancar: marca trabajos `running`/`queued` interrumpidos como `failed`."""
        with self.lock():
            data = self._read_unlocked("jobs")
            updated = 0
            now_iso = normalize_iso_utc(datetime.now(UTC))
            for item in data.values():
                if isinstance(item, dict) and item.get("status") in {"queued", "running"}:
                    item["status"] = "failed"
                    item["error"] = "Interrumpido por reinicio del servidor"
                    item["finished_at"] = now_iso or utc_now_iso()
                    updated += 1
            if updated:
                self._write_unlocked("jobs", data)
            return updated


@lru_cache
def get_gmaps_storage() -> GmapsStorage:
    return GmapsStorage(get_settings().gmaps_data_dir)
