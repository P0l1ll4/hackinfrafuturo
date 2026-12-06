"""Persistencia atómica de datasets JSON v1.0 y gestión de `cache_index.json`."""

from __future__ import annotations

import contextlib
import json
import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any

from app.core.config import get_settings
from app.modules.instagram.normalizer import normalize_timestamp, slugify, validate_dataset_v1
from app.modules.instagram.schemas import CacheIndexEntry, CacheStatus, NormalizedDatasetV1

API_ROOT = Path(__file__).resolve().parents[4]
CACHE_INDEX_FILENAME = "cache_index.json"
CACHE_LOCK_FILENAME = ".cache_index.lock"
VALID_CACHE_STATUSES: frozenset[str] = frozenset({"ready", "in_progress", "failed"})


def to_relative_posix_path(path: Path, base_dir: Path = API_ROOT) -> str:
    """Convierte una ruta a POSIX relativa respecto a `base_dir` si es posible."""
    resolved = path.resolve()
    resolved_base = base_dir.resolve()
    try:
        return resolved.relative_to(resolved_base).as_posix()
    except ValueError:
        return resolved.as_posix()


def atomic_write_json(target_path: Path, payload: Any) -> None:
    """Escribe JSON de manera atómica usando `.tmp` + `fsync` + `os.replace`."""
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


class InstagramStorage:
    """Capa de persistencia local (datasets, media e índice TTL) para el módulo de Instagram."""

    def __init__(self, data_dir: Path, *, base_dir: Path | None = None) -> None:
        self.base_dir = (base_dir or API_ROOT).resolve()
        self.data_dir = (
            data_dir if data_dir.is_absolute() else (self.base_dir / data_dir)
        ).resolve()

    def ensure_directories(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        (self.data_dir / "datasets").mkdir(parents=True, exist_ok=True)
        (self.data_dir / "media").mkdir(parents=True, exist_ok=True)

    @property
    def cache_index_path(self) -> Path:
        return self.data_dir / CACHE_INDEX_FILENAME

    def dataset_path(self, cache_key: str) -> Path:
        return self.data_dir / "datasets" / f"{cache_key}.json"

    def resolve_dataset_path(self, file_path: str) -> Path:
        candidate = Path(file_path)
        return candidate if candidate.is_absolute() else (self.base_dir / candidate).resolve()

    @contextmanager
    def cache_index_lock(
        self,
        *,
        timeout_seconds: float = 10.0,
        stale_seconds: float = 30.0,
        poll_interval: float = 0.05,
    ) -> Iterator[None]:
        """Lock portátil de archivo (`O_CREAT | O_EXCL`) contra escrituras concurrentes."""
        self.ensure_directories()
        lock_path = self.data_dir / CACHE_LOCK_FILENAME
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
                    age = time.time() - lock_path.stat().st_mtime
                    if age > stale_seconds:
                        lock_path.unlink(missing_ok=True)
                        continue
                except FileNotFoundError:
                    continue

                if time.monotonic() >= deadline:
                    raise TimeoutError(
                        f"No se pudo adquirir el lock de cache_index en {timeout_seconds}s: "
                        f"{lock_path}"
                    ) from None
                time.sleep(poll_interval)

        try:
            yield
        finally:
            with contextlib.suppress(OSError):
                lock_path.unlink(missing_ok=True)

    def read_cache_index_unlocked(self, *, initialize_if_missing: bool = False) -> dict[str, Any]:
        self.ensure_directories()
        if not self.cache_index_path.exists():
            if initialize_if_missing:
                atomic_write_json(self.cache_index_path, {})
            return {}

        content = self.cache_index_path.read_text(encoding="utf-8").strip()
        if not content:
            return {}

        parsed = json.loads(content)
        if not isinstance(parsed, dict):
            raise ValueError(
                f"cache_index.json corrupto: se esperaba objeto JSON en {self.cache_index_path}"
            )
        return parsed

    def read_cache_index(
        self, *, initialize_if_missing: bool = False
    ) -> dict[str, CacheIndexEntry]:
        with self.cache_index_lock():
            raw = self.read_cache_index_unlocked(initialize_if_missing=initialize_if_missing)
        return {key: CacheIndexEntry.model_validate(val) for key, val in raw.items()}

    def write_dataset_atomic(self, cache_key: str, dataset: dict[str, Any]) -> Path:
        validate_dataset_v1(dataset)
        self.ensure_directories()
        target = self.dataset_path(cache_key)
        atomic_write_json(target, dataset)
        return target

    def read_dataset(self, cache_key: str, *, file_path: str | None = None) -> NormalizedDatasetV1:
        target = (
            self.resolve_dataset_path(file_path)
            if file_path is not None
            else self.dataset_path(cache_key)
        )
        raw = json.loads(target.read_text(encoding="utf-8"))
        return NormalizedDatasetV1.model_validate(raw)

    def update_cache_entry(
        self,
        *,
        cache_key: str,
        pyme_type: str,
        city: str,
        status: CacheStatus,
        ttl_days: int = 30,
        now: datetime | None = None,
    ) -> CacheIndexEntry:
        if status not in VALID_CACHE_STATUSES:
            raise ValueError(f"Estado de caché inválido: {status!r}")

        current_time = (now or datetime.now(UTC)).astimezone(UTC)
        rel_path = to_relative_posix_path(self.dataset_path(cache_key), base_dir=self.base_dir)

        with self.cache_index_lock():
            index = self.read_cache_index_unlocked()
            previous = index.get(cache_key) if isinstance(index.get(cache_key), dict) else {}

            if status == "ready":
                last_scraped_at: str | None = normalize_timestamp(current_time)
                expires_at: str | None = normalize_timestamp(
                    current_time + timedelta(days=ttl_days)
                )
            else:
                last_scraped_at = previous.get("last_scraped_at")
                expires_at = previous.get("expires_at")

            entry_dict: dict[str, Any] = {
                "pyme_type": slugify(pyme_type),
                "city": slugify(city),
                "status": status,
                "file_path": rel_path,
                "last_scraped_at": last_scraped_at,
                "expires_at": expires_at,
            }
            index[cache_key] = entry_dict
            atomic_write_json(self.cache_index_path, index)
            return CacheIndexEntry.model_validate(entry_dict)

    def fail_interrupted_scrapes(self) -> int:
        """Al arrancar: marca entradas `in_progress` huérfanas como `failed`."""
        with self.cache_index_lock():
            index = self.read_cache_index_unlocked()
            updated = 0
            for entry in index.values():
                if isinstance(entry, dict) and entry.get("status") == "in_progress":
                    entry["status"] = "failed"
                    updated += 1
            if updated:
                atomic_write_json(self.cache_index_path, index)
            return updated


@lru_cache
def get_instagram_storage() -> InstagramStorage:
    return InstagramStorage(get_settings().instagram_data_dir)
