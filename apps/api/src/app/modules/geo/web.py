"""Descarga segura de páginas web (fuentes citadas y auditoría de la web de la marca).

Las URL vienen de respuestas de IA o de usuarios, así que:
- solo se permiten http/https;
- se bloquean hosts que resuelven a IPs privadas, locales o reservadas (evita SSRF);
- se limitan tiempo y tamaño de descarga.
"""

import asyncio
import ipaddress
import json
import re
import socket
from dataclasses import dataclass, field
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse

import httpx

USER_AGENT = "Mozilla/5.0 (compatible; GEO-Audit/0.1)"
MAX_BYTES = 2_000_000
TIMEOUT = 15.0
MAX_REDIRECTS = 5


class FetchError(Exception):
    pass


@dataclass
class Page:
    url: str  # URL final tras redirecciones
    status: int
    html: str
    headers: dict[str, str] = field(default_factory=dict)


async def fetch(url: str) -> Page:
    """GET siguiendo redirecciones manualmente para validar cada salto."""
    current = url
    async with httpx.AsyncClient(
        timeout=TIMEOUT, headers={"User-Agent": USER_AGENT}, follow_redirects=False
    ) as client:
        for _ in range(MAX_REDIRECTS + 1):
            await _ensure_public(current)
            async with client.stream("GET", current) as response:
                if response.is_redirect and "location" in response.headers:
                    current = urljoin(current, response.headers["location"])
                    continue
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    body.extend(chunk)
                    if len(body) > MAX_BYTES:
                        break
                encoding = response.encoding or "utf-8"
                return Page(
                    url=str(response.url),
                    status=response.status_code,
                    html=body.decode(encoding, errors="replace"),
                    headers={k.lower(): v for k, v in response.headers.items()},
                )
    raise FetchError(f"Demasiadas redirecciones: {url}")


async def _ensure_public(url: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise FetchError(f"URL no permitida: {url}")
    try:
        infos = await asyncio.to_thread(socket.getaddrinfo, parsed.hostname, None)
    except socket.gaierror as exc:
        raise FetchError(f"No se pudo resolver {parsed.hostname}") from exc
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if not ip.is_global:
            raise FetchError(f"Host no público bloqueado: {parsed.hostname}")


# ---------- HTML → datos ----------


class _Extractor(HTMLParser):
    SKIP = {"script", "style", "noscript", "svg", "template"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.text: list[str] = []
        self.title = ""
        self.meta: dict[str, str] = {}
        self.json_ld: list[str] = []
        self.h1: list[str] = []
        self._stack: list[str] = []
        self._in_json_ld = False
        self._buffer: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {k.lower(): (v or "") for k, v in attrs}
        if tag == "meta":
            key = (a.get("name") or a.get("property") or "").lower()
            if key:
                self.meta[key] = a.get("content", "")
        if tag == "script" and a.get("type", "").lower() == "application/ld+json":
            self._in_json_ld = True
            self._buffer = []
        self._stack.append(tag)

    def handle_endtag(self, tag: str) -> None:
        if tag == "script" and self._in_json_ld:
            self.json_ld.append("".join(self._buffer))
            self._in_json_ld = False
        if tag in self._stack:
            while self._stack and self._stack.pop() != tag:
                pass

    def handle_data(self, data: str) -> None:
        if self._in_json_ld:
            self._buffer.append(data)
            return
        current = self._stack[-1] if self._stack else ""
        if current == "title":
            self.title += data
        elif current == "h1":
            self.h1.append(data.strip())
        if not any(t in self.SKIP for t in self._stack):
            self.text.append(data)


@dataclass
class ParsedPage:
    title: str
    text: str
    meta: dict[str, str]
    h1: list[str]
    schema_types: list[str]


def parse_html(html: str) -> ParsedPage:
    parser = _Extractor()
    parser.feed(html)
    text = re.sub(r"\s+", " ", " ".join(parser.text)).strip()
    return ParsedPage(
        title=parser.title.strip(),
        text=text,
        meta=parser.meta,
        h1=[h for h in parser.h1 if h],
        schema_types=_schema_types(parser.json_ld),
    )


def _schema_types(blocks: list[str]) -> list[str]:
    types: set[str] = set()

    def walk(node: object) -> None:
        if isinstance(node, dict):
            t = node.get("@type")
            for value in t if isinstance(t, list) else [t]:
                if isinstance(value, str):
                    types.add(value)
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    for block in blocks:
        try:
            walk(json.loads(block))
        except json.JSONDecodeError:
            continue
    return sorted(types)
