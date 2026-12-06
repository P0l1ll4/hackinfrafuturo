"""Colector de Google Maps vía Apify Compass (Perfiles + Reseñas con ventana de 24 meses)."""

from __future__ import annotations

import logging
import time
from collections.abc import Sequence
from datetime import timedelta
from typing import Any
from urllib.parse import quote_plus

from apify_client import ApifyClient

from app.core.config import get_settings
from app.core.logging import log_event
from app.modules.gmaps.normalizer import is_matching_category, normalize_place
from app.modules.gmaps.schemas import PlaceProfile

logger = logging.getLogger("app.modules.gmaps.apify")

PLACES_ACTOR_ID = "compass/crawler-google-places"
REVIEWS_ACTOR_ID = "compass/google-maps-reviews-scraper"
PLACEHOLDER_TOKENS = frozenset({"", "tu_token_aqui", "your_token_here"})
DEFAULT_ACTOR_TIMEOUT_SECONDS = 180


class GmapsCollectorError(RuntimeError):
    """Error crítico al recolectar lugares o reseñas de Google Maps."""


class GmapsNoPlacesFoundError(GmapsCollectorError):
    """No se encontraron locales del rubro en la ubicación indicada."""


class GmapsApifyCollector:
    """Ejecuta `compass/crawler-google-places` y `compass/google-maps-reviews-scraper`."""

    def __init__(
        self,
        api_token: str | None = None,
        *,
        client: Any | None = None,
    ) -> None:
        if client is not None:
            self._client = client
            return

        settings = get_settings()
        token = (api_token if api_token is not None else (settings.apify_api_token or "")).strip()
        if token in PLACEHOLDER_TOKENS:
            raise GmapsCollectorError(
                "APIFY_API_TOKEN no está configurado. Define un token válido en apps/api/.env."
            )
        self._client = ApifyClient(token)

    @staticmethod
    def _extract_field(obj: Any, snake_name: str, camel_name: str) -> Any:
        if isinstance(obj, dict):
            return obj.get(camel_name) if camel_name in obj else obj.get(snake_name)
        val = getattr(obj, snake_name, None)
        return val if val is not None else getattr(obj, camel_name, None)

    def _run_actor(self, actor_id: str, run_input: dict[str, Any]) -> list[dict[str, Any]]:
        started = time.monotonic()
        log_event(
            logger,
            logging.INFO,
            "gmaps_apify_actor_started",
            f"Ejecutando actor de Google Maps {actor_id}",
            actor_id=actor_id,
            run_input_keys=sorted(run_input.keys()),
        )
        try:
            actor_client = self._client.actor(actor_id)
            try:
                run = actor_client.call(
                    run_input=run_input,
                    run_timeout=timedelta(seconds=DEFAULT_ACTOR_TIMEOUT_SECONDS),
                )
            except TypeError:
                run = actor_client.call(run_input=run_input)
        except Exception as exc:
            duration_ms = round((time.monotonic() - started) * 1000, 2)
            log_event(
                logger,
                logging.ERROR,
                "gmaps_apify_actor_failed",
                f"Fallo al invocar actor {actor_id}: {exc}",
                exc_info=True,
                actor_id=actor_id,
                duration_ms=duration_ms,
            )
            raise GmapsCollectorError(f"Fallo al invocar actor {actor_id}: {exc}") from exc

        if run is None:
            raise GmapsCollectorError(f"El actor {actor_id} no retornó información de ejecución.")

        status = self._extract_field(run, "status", "status")
        if status is not None and str(status).upper() != "SUCCEEDED":
            status_msg = self._extract_field(run, "status_message", "statusMessage")
            log_event(
                logger,
                logging.ERROR,
                "gmaps_apify_actor_non_succeeded",
                f"Actor {actor_id} terminó con estado {status}",
                actor_id=actor_id,
                actor_status=str(status),
                status_message=status_msg,
            )
            raise GmapsCollectorError(
                f"Actor {actor_id} terminó con estado {status}: {status_msg or 'sin detalle'}"
            )

        dataset_id = self._extract_field(run, "default_dataset_id", "defaultDatasetId")
        if not dataset_id:
            raise GmapsCollectorError(f"Actor {actor_id} no devolvió defaultDatasetId válido.")

        items = [
            item
            for item in self._client.dataset(str(dataset_id)).iterate_items()
            if isinstance(item, dict)
        ]

        duration_ms = round((time.monotonic() - started) * 1000, 2)
        log_event(
            logger,
            logging.INFO,
            "gmaps_apify_actor_completed",
            f"Actor {actor_id} retornó {len(items)} ítems",
            actor_id=actor_id,
            items_count=len(items),
            duration_ms=duration_ms,
        )
        return items

    def discover_places(
        self,
        *,
        pyme_type: str,
        city: str,
        max_places: int = 5,
    ) -> list[PlaceProfile]:
        """Descubre locales del rubro en `city` trayendo perfil completo y posición en Maps."""
        crawl_limit = min(30, max(max_places + 4, max_places))
        run_input = {
            "searchStringsArray": [pyme_type.strip()],
            "locationQuery": city.strip(),
            "maxCrawledPlacesPerSearch": crawl_limit,
            "maxReviews": 0,
            "language": "es",
            "skipClosedPlaces": True,
        }

        raw_places = self._run_actor(PLACES_ACTOR_ID, run_input)

        matched: list[PlaceProfile] = []
        seen_ids: set[str] = set()
        filtered_out = 0

        for idx, raw_item in enumerate(raw_places, start=1):
            place = normalize_place(raw_item, maps_rank_position=idx)
            if place.place_id in seen_ids:
                continue
            if not is_matching_category(pyme_type, place.categories, place.name):
                filtered_out += 1
                continue
            seen_ids.add(place.place_id)
            matched.append(place)
            if len(matched) >= max_places:
                break

        log_event(
            logger,
            logging.INFO,
            "gmaps_discovery_completed",
            f"Descubrimiento GMaps para '{pyme_type}' en '{city}': "
            f"{len(matched)} locales válidos ({filtered_out} filtrados por categoría).",
            pyme_type=pyme_type,
            city=city,
            raw_count=len(raw_places),
            matched_count=len(matched),
            filtered_out=filtered_out,
        )

        if not matched:
            raise GmapsNoPlacesFoundError(
                f"No se encontraron locales de '{pyme_type}' en '{city}' en Google Maps."
            )
        return matched

    def _crawl_places(self, run_input: dict[str, Any]) -> list[PlaceProfile]:
        """Locales sin reseñas ni posición de ranking (no vienen de la búsqueda por rubro)."""
        raw_places = self._run_actor(
            PLACES_ACTOR_ID, {**run_input, "maxReviews": 0, "language": "es"}
        )
        unique: dict[str, PlaceProfile] = {}
        for raw_item in raw_places:
            place = normalize_place(raw_item)
            unique.setdefault(place.place_id, place)
        return list(unique.values())

    def search_places(self, *, query: str, city: str, limit: int = 5) -> list[PlaceProfile]:
        """Busca en Maps por nombre del negocio para encontrar la ficha de la pyme cliente."""
        return self._crawl_places(
            {
                "searchStringsArray": [query.strip()],
                "locationQuery": city.strip(),
                "maxCrawledPlacesPerSearch": limit,
            }
        )[:limit]

    def fetch_place_by_url(self, url: str) -> PlaceProfile | None:
        """Ficha exacta a partir de un link de Maps (o de la URL armada con su place_id)."""
        places = self._crawl_places({"startUrls": [{"url": url}], "maxCrawledPlacesPerSearch": 1})
        return places[0] if places else None

    @staticmethod
    def _build_place_url(place: PlaceProfile) -> str:
        if place.url and place.url.startswith(("http://", "https://")):
            return place.url
        query = quote_plus(place.name)
        return f"https://www.google.com/maps/search/?api=1&query={query}&query_place_id={place.place_id}"

    def fetch_reviews_for_places(
        self,
        places: Sequence[PlaceProfile],
        *,
        max_reviews_per_place: int = 50,
        reviews_start_date: str,
    ) -> dict[str, list[dict[str, Any]]]:
        """Descarga reseñas recientes (ordenadas por `newest`, ventana 24m) sin datos personales."""
        if not places:
            return {}

        url_to_place_id: dict[str, str] = {}
        start_urls: list[dict[str, str]] = []
        known_ids: set[str] = set()

        for place in places:
            url = self._build_place_url(place)
            url_to_place_id[url] = place.place_id
            known_ids.add(place.place_id)
            start_urls.append({"url": url})

        run_input = {
            "startUrls": start_urls,
            "maxReviews": max_reviews_per_place,
            "reviewsSort": "newest",
            "reviewsStartDate": reviews_start_date,
            "language": "es",
            "personalData": False,
        }

        raw_reviews = self._run_actor(REVIEWS_ACTOR_ID, run_input)

        grouped: dict[str, list[dict[str, Any]]] = {p.place_id: [] for p in places}
        for item in raw_reviews:
            # Ignorar ítems de resumen/error que no son reseñas válidas.
            if item.get("stars") is None and item.get("rating") is None:
                continue

            pid = str(item.get("placeId") or item.get("place_id") or "").strip()
            if pid not in known_ids:
                item_url = str(item.get("url") or item.get("searchPageUrl") or "").strip()
                pid = url_to_place_id.get(item_url, "")
            if not pid and len(places) == 1:
                pid = places[0].place_id
            if pid in grouped:
                grouped[pid].append(item)

        log_event(
            logger,
            logging.INFO,
            "gmaps_reviews_fetched",
            f"Se recolectaron {sum(len(v) for v in grouped.values())} reseñas "
            f"para {len(places)} locales.",
            places_count=len(places),
            total_reviews=sum(len(v) for v in grouped.values()),
            reviews_start_date=reviews_start_date,
        )
        return grouped
