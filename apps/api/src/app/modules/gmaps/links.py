"""Links de Google Maps que manda el cliente: validación, links cortos y place_id."""

from __future__ import annotations

import re
from collections.abc import Callable
from urllib.parse import parse_qs, urljoin, urlparse

import httpx

MAX_REDIRECTS = 5
_GOOGLE_HOST_RE = re.compile(r"(?:www\.|maps\.)?google\.[a-z]{2,3}(?:\.[a-z]{2})?")

HttpGet = Callable[[str], httpx.Response]


def _default_get(url: str) -> httpx.Response:
    return httpx.get(url, follow_redirects=False, timeout=10.0)


def _is_short_link(url: str) -> bool:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    return host == "maps.app.goo.gl" or (host == "goo.gl" and parsed.path.startswith("/maps"))


def is_maps_url(url: str) -> bool:
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"}:
        return False
    host = (parsed.hostname or "").lower()
    if _is_short_link(url):
        return True
    if not _GOOGLE_HOST_RE.fullmatch(host):
        return False
    return host.startswith("maps.") or parsed.path.startswith("/maps")


def resolve_maps_url(url: str, *, http_get: HttpGet | None = None) -> str:
    """Valida el link y sigue las redirecciones de un link corto hasta la URL larga de Maps."""
    current = url.strip()
    if not is_maps_url(current):
        raise ValueError("El link no es de Google Maps.")
    get = http_get or _default_get
    for _ in range(MAX_REDIRECTS):
        if not _is_short_link(current):
            return current
        response = get(current)
        location = response.headers.get("location")
        if response.status_code not in {301, 302, 303, 307, 308} or not location:
            raise ValueError("El link corto de Google Maps no redirige a una ficha.")
        current = urljoin(current, location)
        if not is_maps_url(current):
            raise ValueError("El link corto no lleva a Google Maps.")
    raise ValueError("Demasiadas redirecciones en el link de Google Maps.")


def place_id_from_url(url: str) -> str | None:
    """place_id explícito del link (`query_place_id=` o `q=place_id:`), si lo trae."""
    query = parse_qs(urlparse(url).query)
    if values := query.get("query_place_id"):
        return values[0].strip() or None
    for value in query.get("q", []):
        if value.startswith("place_id:"):
            return value.removeprefix("place_id:").strip() or None
    return None


def place_url(place_id: str) -> str:
    return f"https://www.google.com/maps/place/?q=place_id:{place_id}"
