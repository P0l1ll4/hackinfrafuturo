"""Lectura/escritura atómica de datasets JSON y gestión de `cache_index.json`."""

from __future__ import annotations

import json
import os
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, Literal

from worker.normalizer import normalize_timestamp, slugify, validate_dataset_v1

CacheStatus = Literal["ready", "in_progress", "failed"]
VALID_CACHE_STATUSES: frozenset[str] = frozenset({"ready", "in_progress", "failed"})

MODULE_ROOT = Path(__file__).resolve().parent.parent
CACHE_INDEX_FILENAME = "cache_index.json"
CACHE_LOCK_FILENAME = ".cache_index.lock"


def resolve_data_dir(data_dir: str | Path | None = None, base_dir: Path = MODULE_ROOT) -> Path:
    """Resuelve el directorio de datos de forma segura relativa a la raíz del módulo."""
    raw = data_dir if data_dir is not None else os.getenv("DATA_DIR", "./data")
    path = Path(raw)
    if not path.is_absolute():
        path = (base_dir / path).resolve()
    return path


def ensure_data_directories(data_dir: Path) -> None:
    """Crea la estructura de carpetas local (`data/`, `datasets/`, `media/`, `logs/`)."""
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "datasets").mkdir(parents=True, exist_ok=True)
    (data_dir / "media").mkdir(parents=True, exist_ok=True)
    (data_dir / "logs").mkdir(parents=True, exist_ok=True)


def to_relative_posix_path(path: Path, base_dir: Path = MODULE_ROOT) -> str:
    """Convierte una ruta a POSIX relativa respecto a la raíz del módulo si es posible."""
    resolved = path.resolve()
    resolved_base = base_dir.resolve()
    try:
        return resolved.relative_to(resolved_base).as_posix()
    except ValueError:
        return resolved.as_posix()


def get_cache_index_path(data_dir: Path) -> Path:
    return data_dir / CACHE_INDEX_FILENAME


def get_dataset_path(data_dir: Path, cache_key: str) -> Path:
    return data_dir / "datasets" / f"{cache_key}.json"


def atomic_write_json(target_path: Path, payload: Any) -> None:
    """Escribe JSON de manera atómica usando un archivo temporal `.tmp` + `os.replace`."""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target_path.with_name(f"{target_path.name}.tmp")
    serialized = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"

    try:
        with open(tmp_path, "w", encoding="utf-8") as handle:
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target_path)
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise


@contextmanager
def cache_index_lock(
    data_dir: Path,
    *,
    timeout_seconds: float = 10.0,
    stale_seconds: float = 30.0,
    poll_interval: float = 0.05,
) -> Iterator[None]:
    """Lock de archivo portátil (`O_CREAT | O_EXCL`) compartido con el orquestador TS."""
    ensure_data_directories(data_dir)
    lock_path = data_dir / CACHE_LOCK_FILENAME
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
                    f"No se pudo adquirir el lock de cache_index en {timeout_seconds}s: {lock_path}"
                )
            time.sleep(poll_interval)

    try:
        yield
    finally:
        try:
            lock_path.unlink(missing_ok=True)
        except OSError:
            pass


def read_cache_index(data_dir: Path, *, initialize_if_missing: bool = False) -> dict[str, Any]:
    """Lee `data/cache_index.json`; si no existe retorna `{}` (e inicializa si se indica)."""
    ensure_data_directories(data_dir)
    index_path = get_cache_index_path(data_dir)
    if not index_path.exists():
        if initialize_if_missing:
            atomic_write_json(index_path, {})
        return {}

    content = index_path.read_text(encoding="utf-8").strip()
    if not content:
        return {}

    parsed = json.loads(content)
    if not isinstance(parsed, dict):
        raise ValueError(f"cache_index.json corrupto: se esperaba un objeto JSON en {index_path}")
    return parsed


def write_dataset_atomic(
    data_dir: Path,
    cache_key: str,
    dataset: dict[str, Any],
) -> Path:
    """Valida el esquema v1.0 y persiste el dataset atómicamente en `data/datasets/{cache_key}.json`."""
    validate_dataset_v1(dataset)
    ensure_data_directories(data_dir)
    dataset_path = get_dataset_path(data_dir, cache_key)
    atomic_write_json(dataset_path, dataset)
    return dataset_path


def update_cache_index_entry(
    *,
    data_dir: Path,
    cache_key: str,
    pyme_type: str,
    city: str,
    status: CacheStatus,
    ttl_days: int = 30,
    base_dir: Path = MODULE_ROOT,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Actualiza atómicamente una entrada en `data/cache_index.json` bajo lock."""
    if status not in VALID_CACHE_STATUSES:
        raise ValueError(f"Estado de caché inválido: {status!r}")

    current_time = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    dataset_rel_path = to_relative_posix_path(
        get_dataset_path(data_dir, cache_key),
        base_dir=base_dir,
    )

    with cache_index_lock(data_dir):
        index = read_cache_index(data_dir)
        previous = index.get(cache_key) if isinstance(index.get(cache_key), dict) else {}

        if status == "ready":
            last_scraped_at: str | None = normalize_timestamp(current_time)
            expires_at: str | None = normalize_timestamp(
                current_time + timedelta(days=ttl_days)
            )
        else:
            last_scraped_at = previous.get("last_scraped_at")
            expires_at = previous.get("expires_at")

        entry: dict[str, Any] = {
            "pyme_type": slugify(pyme_type),
            "city": slugify(city),
            "status": status,
            "file_path": dataset_rel_path,
            "last_scraped_at": last_scraped_at,
            "expires_at": expires_at,
        }
        index[cache_key] = entry
        atomic_write_json(get_cache_index_path(data_dir), index)
        return entry
