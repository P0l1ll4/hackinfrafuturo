"""Descarga local de miniaturas/imágenes de Instagram antes de que expiren."""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any

import httpx

from worker.file_storage import MODULE_ROOT, to_relative_posix_path
from worker.logger import log_event
from worker.normalizer import normalize_handle, sanitize_path_segment

logger = logging.getLogger("worker.media")

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
)


class MediaDownloadError(RuntimeError):
    """Error al descargar o guardar localmente una imagen de Instagram."""


class MediaDownloader:
    """Descarga `displayUrl` en `data/media/{cacheKey}/{ig_handle}/{shortcode}.jpg`."""

    def __init__(
        self,
        *,
        data_dir: Path,
        base_dir: Path = MODULE_ROOT,
        timeout_seconds: float = 20.0,
        max_retries: int = 2,
        http_client: httpx.Client | None = None,
    ) -> None:
        self.data_dir = data_dir
        self.base_dir = base_dir
        self.timeout_seconds = timeout_seconds
        self.max_retries = max(1, max_retries)
        self._owns_client = http_client is None
        self._client = http_client or httpx.Client(
            timeout=timeout_seconds,
            follow_redirects=True,
            headers={"User-Agent": DEFAULT_USER_AGENT},
        )

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> MediaDownloader:
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    def build_target_path(
        self,
        *,
        cache_key: str,
        ig_handle: str,
        shortcode: str,
    ) -> Path:
        safe_cache_key = sanitize_path_segment(cache_key)
        safe_handle = sanitize_path_segment(normalize_handle(ig_handle))
        safe_shortcode = sanitize_path_segment(shortcode)
        return self.data_dir / "media" / safe_cache_key / safe_handle / f"{safe_shortcode}.jpg"

    def download_image(
        self,
        *,
        display_url: str | None,
        cache_key: str,
        ig_handle: str,
        shortcode: str,
        overwrite: bool = False,
        strict: bool = False,
    ) -> str:
        """Descarga la miniatura y retorna la ruta local relativa (`local_media_path`)."""
        if not display_url or not display_url.strip().startswith(("http://", "https://")):
            if strict:
                raise MediaDownloadError(
                    f"URL de imagen ausente o inválida para {ig_handle}/{shortcode}."
                )
            return ""

        target_path = self.build_target_path(
            cache_key=cache_key,
            ig_handle=ig_handle,
            shortcode=shortcode,
        )
        target_path.parent.mkdir(parents=True, exist_ok=True)

        if not overwrite and target_path.exists() and target_path.stat().st_size > 0:
            return to_relative_posix_path(target_path, base_dir=self.base_dir)

        tmp_path = target_path.with_name(f"{target_path.name}.tmp")
        last_error: Exception | None = None

        for attempt in range(1, self.max_retries + 1):
            try:
                response = self._client.get(display_url.strip())
                response.raise_for_status()
                content = response.content
                if not content:
                    raise MediaDownloadError(
                        f"Respuesta vacía al descargar imagen para {ig_handle}/{shortcode}."
                    )

                with open(tmp_path, "wb") as handle:
                    handle.write(content)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(tmp_path, target_path)

                return to_relative_posix_path(target_path, base_dir=self.base_dir)
            except Exception as exc:
                last_error = exc
                if tmp_path.exists():
                    try:
                        tmp_path.unlink()
                    except OSError:
                        pass
                log_event(
                    logger,
                    logging.WARNING,
                    "media_download_retry_failed",
                    f"Intento {attempt}/{self.max_retries} fallido descargando imagen {ig_handle}/{shortcode}: {exc}",
                    attempt=attempt,
                    max_retries=self.max_retries,
                    ig_handle=ig_handle,
                    shortcode=shortcode,
                    display_url=display_url,
                )

        if strict and last_error is not None:
            raise MediaDownloadError(
                f"No se pudo descargar la imagen para {ig_handle}/{shortcode}: {last_error}"
            ) from last_error

        return ""
