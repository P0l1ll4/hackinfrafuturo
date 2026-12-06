"""Persistencia en archivos JSON normalizados: un archivo por colección, `{id: registro}`.

Los servicios solo usan esta interfaz, así que se puede sustituir por una base de datos
(por ejemplo Supabase) sin tocar el resto del módulo.
"""

import asyncio
import json
import os
import tempfile
from collections.abc import Callable
from functools import lru_cache
from pathlib import Path
from typing import Any

from app.core.config import get_settings

Record = dict[str, Any]

COLLECTIONS = (
    "brands",
    "prompts",
    "rounds",
    "responses",
    "mentions",
    "insights",
    "recommendations",
    "sources",
    "audits",
)


class JsonStore:
    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir
        self._locks: dict[str, asyncio.Lock] = {}

    # ----- API pública -----

    async def insert(self, collection: str, record: Record) -> Record:
        async with self._lock(collection):
            data = await self._read(collection)
            data[record["id"]] = record
            await self._write(collection, data)
        return record

    async def insert_many(self, collection: str, records: list[Record]) -> None:
        if not records:
            return
        async with self._lock(collection):
            data = await self._read(collection)
            data.update({r["id"]: r for r in records})
            await self._write(collection, data)

    async def get(self, collection: str, record_id: str) -> Record | None:
        return (await self._read(collection)).get(record_id)

    async def list(
        self, collection: str, where: Callable[[Record], bool] | None = None, **equals: Any
    ) -> list[Record]:
        """Filtra por igualdad de campos (`brand_id=...`) y/o con una función `where`."""
        records = (await self._read(collection)).values()
        return [
            r
            for r in records
            if all(r.get(k) == v for k, v in equals.items()) and (where is None or where(r))
        ]

    async def increment(self, collection: str, record_id: str, field: str, by: int = 1) -> None:
        """Suma atómica (evita perder cuentas con escrituras concurrentes)."""
        async with self._lock(collection):
            data = await self._read(collection)
            if record_id in data:
                data[record_id][field] = data[record_id].get(field, 0) + by
                await self._write(collection, data)

    async def delete_where(
        self, collection: str, where: Callable[[Record], bool] | None = None, **equals: Any
    ) -> int:
        """Borra los registros que cumplen el filtro y devuelve cuántos se borraron."""
        async with self._lock(collection):
            data = await self._read(collection)
            keep = {
                k: r
                for k, r in data.items()
                if not (
                    all(r.get(f) == v for f, v in equals.items()) and (where is None or where(r))
                )
            }
            deleted = len(data) - len(keep)
            if deleted:
                await self._write(collection, keep)
            return deleted

    async def update(self, collection: str, record_id: str, **changes: Any) -> Record:
        async with self._lock(collection):
            data = await self._read(collection)
            if record_id not in data:
                raise KeyError(f"{collection}/{record_id} no existe")
            data[record_id].update(changes)
            await self._write(collection, data)
            return data[record_id]

    # ----- internos -----

    def _lock(self, collection: str) -> asyncio.Lock:
        if collection not in COLLECTIONS:
            raise ValueError(f"Colección desconocida: {collection}")
        return self._locks.setdefault(collection, asyncio.Lock())

    def _path(self, collection: str) -> Path:
        return self.data_dir / f"{collection}.json"

    async def _read(self, collection: str) -> dict[str, Record]:
        path = self._path(collection)
        return await asyncio.to_thread(_read_json, path)

    async def _write(self, collection: str, data: dict[str, Record]) -> None:
        await asyncio.to_thread(_write_json_atomic, self._path(collection), data)


def _read_json(path: Path) -> dict[str, Record]:
    if not path.exists():
        return {}
    with path.open(encoding="utf-8") as f:
        data: dict[str, Record] = json.load(f)
    return data


def _write_json_atomic(path: Path, data: dict[str, Record]) -> None:
    """Escribe en un temporal y lo renombra: nunca deja el archivo a medio escribir."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


@lru_cache
def get_store() -> JsonStore:
    return JsonStore(get_settings().geo_data_dir)
