"""Normalización, categorías equivalentes por rubro, enmascaramiento PII y detección de rachas."""

from __future__ import annotations

import hashlib
import math
import re
import unicodedata
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from app.modules.gmaps.schemas import (
    CompetitorGroupSummary,
    OpeningHourEntry,
    PlaceBenchmark,
    PlaceProfile,
    Review,
)

# Categorías equivalentes y exclusiones por rubro (evita colar tiendas de mascotas en veterinarias).
CATEGORY_RULES: dict[str, dict[str, tuple[str, ...]]] = {
    "veterinaria": {
        "include": (
            "veterinar",
            "hospital de animales",
            "hospital veterinario",
            "clinica veterinaria",
            "centro veterinario",
            "animal hospital",
            "emergency veterinarian",
            "vet",
        ),
        "exclude_only": (
            "tienda de mascotas",
            "pet store",
            "pet shop",
            "pet supply",
            "alimento para mascotas",
            "peluqueria canina",
            "peluquero de mascotas",
            "pet groomer",
        ),
    },
    "restaurante": {
        "include": (
            "restauran",
            "bistro",
            "parrilla",
            "pizzeria",
            "marisqueria",
            "sushi",
            "comida",
            "gastronomia",
        ),
        "exclude_only": ("supermercado", "minimarket", "distribuidora"),
    },
    "peluqueria": {
        "include": (
            "peluqueria",
            "salon de belleza",
            "barberia",
            "hair salon",
            "barber",
            "estilista",
            "beauty salon",
        ),
        "exclude_only": ("peluqueria canina", "pet groomer", "tienda de cosmeticos"),
    },
    "cafeteria": {
        "include": ("cafeter", "cafe", "coffee", "tostadur", "salon de te", "pasteleria"),
        "exclude_only": ("supermercado", "distribuidora"),
    },
    "dentista": {
        "include": ("dentist", "dental", "odontolog", "ortodonci"),
        "exclude_only": ("farmacia", "laboratorio clinico"),
    },
    "panaderia": {
        "include": ("panader", "bakery", "pasteleria", "amasanderia"),
        "exclude_only": ("supermercado",),
    },
}

_HTML_BR_RE = re.compile(r"<br\s*/?>", re.IGNORECASE)
_ORG_PREFIX_BEFORE_VET_RE = re.compile(
    r"(?:hospital|cl[ií]nic[oa]|centro|m[eé]dic[oa]|consulta)\s+$",
    re.IGNORECASE,
)
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_RUT_RE = re.compile(r"\b\d{1,2}\.?\d{3}\.?\d{3}-[0-9kK]\b")
_PHONE_RE = re.compile(
    r"(?:\+?\d{1,3}[\s.-]?)?(?:\(?\d{1,3}\)?[\s.-]?)?\b\d{4}[\s.-]?\d{4}\b|\+56\s?9\s?\d{4}\s?\d{4}"
)
_NAMED_PERSON_RE = re.compile(
    r"\b(?i:("
    r"doctora|doctor|dra\.?|dr\.?|veterinaria|veterinario|"
    r"señorita|senorita|srta\.?|señora|senora|sra\.?|señor|senor|sr\.?|"
    r"don|doña|dona|atendid[oa]\s+por|gracias\s+a"
    r"))\s+([A-ZÁÉÍÓÚÑ][a-záéíóúñ]{2,}(?:\s+[A-ZÁÉÍÓÚÑ][a-záéíóúñ]{2,})?)"
)
_NON_PERSON_TOKENS = frozenset(
    {
        "veterinaria",
        "clinica",
        "hospital",
        "centro",
        "valparaiso",
        "vina",
        "santiago",
        "chile",
        "dios",
        "todos",
        "todo",
        "excelente",
        "muy",
        "siempre",
        "super",
    }
)


def normalize_text(value: str) -> str:
    """Normaliza texto a minúsculas sin tildes para comparaciones consistentes."""
    decomposed = unicodedata.normalize("NFKD", value.strip().lower())
    without_accents = "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")
    return re.sub(r"\s+", " ", without_accents).strip()


_NAME_STOPWORDS = {"el", "la", "los", "las", "de", "del", "y", "e", "en", "spa", "ltda"}


def is_same_business(client_name: str, place_name: str, pyme_type: str = "") -> bool:
    """¿El local de Maps es la pyme cliente? Google suele usar nombres más largos.

    "Sebanic mascotas" coincide con "Clínica Veterinaria Sebanic Mascotas - Sucursal Rancagua":
    todas las palabras del nombre dado están en el de Maps. Las palabras del rubro no bastan
    por sí solas ("Veterinaria" no coincide con cualquier veterinaria).
    """
    client = normalize_text(client_name)
    place = normalize_text(place_name)
    if not client or not place:
        return False
    if client == place:
        return True
    client_words = set(re.findall(r"[a-z0-9]+", client)) - _NAME_STOPWORDS
    place_words = set(re.findall(r"[a-z0-9]+", place))
    rubro_words = set(re.findall(r"[a-z0-9]+", normalize_text(pyme_type)))
    distinctive = client_words - rubro_words
    return bool(distinctive) and client_words <= place_words


def resolve_rubro_key(pyme_type: str) -> str:
    norm = normalize_text(pyme_type)
    for key in CATEGORY_RULES:
        if key in norm or norm in key:
            return key
    return norm


def is_matching_category(
    pyme_type: str,
    categories: Sequence[str],
    place_name: str = "",
) -> bool:
    """Clasifica si un local pertenece al rubro, filtrando falsos positivos de Maps."""
    norm_cats = [normalize_text(c) for c in categories if c and c.strip()]
    norm_name = normalize_text(place_name)
    rubro_key = resolve_rubro_key(pyme_type)
    rules = CATEGORY_RULES.get(rubro_key)

    if rules is None:
        if not norm_cats:
            return rubro_key in norm_name
        return any(rubro_key in cat for cat in norm_cats) or rubro_key in norm_name

    include_terms = rules["include"]
    exclude_terms = rules["exclude_only"]

    if not norm_cats:
        return any(term in norm_name for term in include_terms)

    has_include = any(any(term in cat for term in include_terms) for cat in norm_cats)
    if has_include:
        return True

    has_only_excluded = all(any(term in cat for term in exclude_terms) for cat in norm_cats)
    if has_only_excluded:
        return False

    return any(term in norm_name for term in include_terms)


def mask_pii(text: str) -> str:
    """Enmascara datos personales (emails, teléfonos, RUT y nombres propios) según Ley 21.719."""
    if not text:
        return ""

    cleaned = _HTML_BR_RE.sub("\n", text)
    cleaned = _EMAIL_RE.sub("[EMAIL]", cleaned)
    cleaned = _RUT_RE.sub("[RUT]", cleaned)
    cleaned = _PHONE_RE.sub("[TELEFONO]", cleaned)

    def _replace_person(match: re.Match[str]) -> str:
        prefix = match.group(1)
        candidate = match.group(2)
        if normalize_text(prefix) in {"veterinario", "veterinaria"}:
            before = cleaned[: match.start()]
            if _ORG_PREFIX_BEFORE_VET_RE.search(before):
                return match.group(0)
        tokens = [normalize_text(tok) for tok in candidate.split()]
        if any(tok in _NON_PERSON_TOKENS for tok in tokens):
            return match.group(0)
        return f"{prefix} [NOMBRE]"

    cleaned = _NAMED_PERSON_RE.sub(_replace_person, cleaned)
    return cleaned.strip()


def normalize_iso_utc(value: Any, *, fallback: datetime | None = None) -> str:
    """Estandariza timestamps de Apify/Maps a ISO-8601 UTC (`YYYY-MM-DDTHH:MM:SSZ`)."""
    dt: datetime | None = None
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        epoch = float(value)
        if epoch > 1e11:
            epoch /= 1000.0
        dt = datetime.fromtimestamp(epoch, tz=UTC)
    elif isinstance(value, str) and value.strip():
        raw = value.strip()
        iso_candidate = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
        try:
            dt = datetime.fromisoformat(iso_candidate)
        except ValueError:
            dt = None

    if dt is None:
        dt = fallback or datetime.now(UTC)
    dt = dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso_utc(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        iso_candidate = value[:-1] + "+00:00" if value.endswith("Z") else value
        dt = datetime.fromisoformat(iso_candidate)
        return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
    except ValueError:
        return None


def _safe_int(value: Any, default: int = 0) -> int:
    if value is None or isinstance(value, bool):
        return default
    try:
        parsed = int(float(value))
    except (TypeError, ValueError):
        return default
    return parsed if parsed >= 0 else default


def _safe_float(value: Any, default: float = 0.0) -> float:
    if value is None or isinstance(value, bool):
        return default
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    return parsed if parsed >= 0.0 else default


def normalize_place(
    raw_place: Mapping[str, Any],
    *,
    maps_rank_position: int | None = None,
) -> PlaceProfile:
    """Normaliza un resultado crudo de `compass/crawler-google-places` a `PlaceProfile`."""
    place_id = str(raw_place.get("placeId") or raw_place.get("place_id") or "").strip()
    name = str(raw_place.get("title") or raw_place.get("name") or "").strip()
    if not place_id:
        fallback_seed = f"{name}|{raw_place.get('url', '')}|{raw_place.get('address', '')}"
        place_id = "gen_" + hashlib.sha256(fallback_seed.encode("utf-8")).hexdigest()[:16]
    if not name:
        name = place_id

    location = raw_place.get("location")
    lat: float | None = None
    lng: float | None = None
    if isinstance(location, Mapping):
        if location.get("lat") is not None:
            lat = float(location["lat"])
        if location.get("lng") is not None:
            lng = float(location["lng"])
    else:
        if raw_place.get("lat") is not None:
            lat = float(raw_place["lat"])
        if raw_place.get("lng") is not None:
            lng = float(raw_place["lng"])

    raw_categories = raw_place.get("categories")
    categories: list[str] = []
    if isinstance(raw_categories, list):
        categories = [str(c).strip() for c in raw_categories if isinstance(c, str) and c.strip()]
    primary_category = raw_place.get("categoryName") or raw_place.get("primary_category")
    if isinstance(primary_category, str) and primary_category.strip():
        primary = primary_category.strip()
        if primary not in categories:
            categories.insert(0, primary)
    else:
        primary = categories[0] if categories else None

    raw_hours = raw_place.get("openingHours") or raw_place.get("opening_hours") or []
    opening_hours: list[OpeningHourEntry] = []
    if isinstance(raw_hours, list):
        for entry in raw_hours:
            if isinstance(entry, Mapping):
                day = str(entry.get("day") or "").strip()
                hours = str(entry.get("hours") or "").strip()
                if day:
                    opening_hours.append(OpeningHourEntry(day=day, hours=hours))

    raw_attributes = raw_place.get("additionalInfo") or raw_place.get("attributes") or {}
    attributes = dict(raw_attributes) if isinstance(raw_attributes, Mapping) else {}

    rating = min(5.0, round(_safe_float(raw_place.get("totalScore") or raw_place.get("rating")), 2))
    reviews_count = _safe_int(raw_place.get("reviewsCount") or raw_place.get("reviews_count"))
    photos_count = _safe_int(raw_place.get("imagesCount") or raw_place.get("photos_count"))

    website = raw_place.get("website")
    phone = raw_place.get("phone") or raw_place.get("phoneUnformatted")
    url = raw_place.get("url")
    address = raw_place.get("address") or raw_place.get("street")

    return PlaceProfile(
        place_id=place_id,
        name=name,
        url=str(url).strip() if isinstance(url, str) and url.strip() else None,
        address=str(address).strip() if isinstance(address, str) and address.strip() else None,
        lat=lat,
        lng=lng,
        primary_category=primary,
        categories=categories,
        rating=rating,
        reviews_count=reviews_count,
        photos_count=photos_count,
        opening_hours=opening_hours,
        website=str(website).strip() if isinstance(website, str) and website.strip() else None,
        phone=str(phone).strip() if isinstance(phone, str) and phone.strip() else None,
        attributes=attributes,
        maps_rank_position=maps_rank_position,
    )


def normalize_review(
    raw_review: Mapping[str, Any],
    *,
    place_id: str,
    seen_at: datetime | None = None,
) -> Review:
    """Normaliza una reseña de Apify/Maps eliminando autor y enmascarando PII."""
    now_iso = normalize_iso_utc(seen_at or datetime.now(UTC))

    raw_text = raw_review.get("text")
    if raw_text is None:
        raw_text = raw_review.get("textTranslated") or ""
    sanitized_text = mask_pii(str(raw_text))

    stars_raw = raw_review.get("stars") or raw_review.get("rating") or 1
    stars = max(1, min(5, _safe_int(stars_raw, default=1)))

    published_at = normalize_iso_utc(
        raw_review.get("publishedAtDate")
        or raw_review.get("published_at")
        or raw_review.get("publishAt"),
        fallback=seen_at,
    )

    edited_raw = raw_review.get("editedAtDate") or raw_review.get("edited_at")
    edited_at = normalize_iso_utc(edited_raw) if edited_raw else None

    owner_resp_raw = (
        raw_review.get("responseFromOwnerText")
        or raw_review.get("owner_response")
        or raw_review.get("ownerAnswer")
    )
    owner_response = (
        mask_pii(str(owner_resp_raw))
        if isinstance(owner_resp_raw, str) and owner_resp_raw.strip()
        else None
    )

    owner_resp_date_raw = raw_review.get("responseFromOwnerDate") or raw_review.get(
        "owner_response_at"
    )
    owner_response_at = normalize_iso_utc(owner_resp_date_raw) if owner_resp_date_raw else None

    review_id = str(raw_review.get("reviewId") or raw_review.get("review_id") or "").strip()
    if not review_id:
        seed = f"{place_id}|{published_at}|{stars}|{sanitized_text[:80]}"
        review_id = "rev_" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:20]

    language_raw = raw_review.get("originalLanguage") or raw_review.get("language")
    language = (
        str(language_raw).strip().lower()
        if isinstance(language_raw, str) and language_raw.strip()
        else None
    )

    return Review(
        review_id=review_id,
        place_id=place_id,
        stars=stars,
        text=sanitized_text,
        language=language,
        published_at=published_at,
        edited_at=edited_at,
        owner_response=owner_response,
        owner_response_at=owner_response_at,
        first_seen_at=now_iso,
        last_seen_at=now_iso,
        suspicious_burst_flagged=False,
    )


def flag_suspicious_bursts(
    reviews: Sequence[Review],
    *,
    window_hours: int = 72,
    min_burst_reviews: int = 5,
    min_burst_share: float = 0.35,
    absolute_burst_threshold: int = 8,
) -> tuple[list[Review], int, str | None]:
    """Detecta rachas sospechosas de reseñas de 5★ en ventanas cortas (posibles reseñas falsas)."""
    total = len(reviews)
    if total < min_burst_reviews:
        return list(reviews), 0, None

    five_star_timed: list[tuple[datetime, str]] = []
    for review in reviews:
        if review.stars == 5:
            dt = parse_iso_utc(review.published_at)
            if dt is not None:
                five_star_timed.append((dt, review.review_id))

    five_star_timed.sort(key=lambda pair: pair[0])
    flagged_ids: set[str] = set()
    max_burst_len = 0
    window_delta = timedelta(hours=window_hours)

    left = 0
    for right in range(len(five_star_timed)):
        while five_star_timed[right][0] - five_star_timed[left][0] > window_delta:
            left += 1
        burst_size = right - left + 1
        if burst_size >= min_burst_reviews and (
            (burst_size / total) >= min_burst_share or burst_size >= absolute_burst_threshold
        ):
            max_burst_len = max(max_burst_len, burst_size)
            for idx in range(left, right + 1):
                flagged_ids.add(five_star_timed[idx][1])

    updated = [
        review.model_copy(update={"suspicious_burst_flagged": review.review_id in flagged_ids})
        for review in reviews
    ]
    alert = (
        f"Racha sospechosa detectada: {max_burst_len} reseñas de 5★ en {window_hours}h "
        f"({len(flagged_ids)} reseñas marcadas de {total})."
        if flagged_ids
        else None
    )
    return updated, len(flagged_ids), alert


def haversine_meters(
    lat1: float | None,
    lng1: float | None,
    lat2: float | None,
    lng2: float | None,
) -> float | None:
    """Distancia geográfica exacta en metros entre dos coordenadas."""
    if None in (lat1, lng1, lat2, lng2):
        return None
    assert lat1 is not None and lng1 is not None and lat2 is not None and lng2 is not None
    earth_radius = 6_371_000.0
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    d_phi = math.radians(lat2 - lat1)
    d_lambda = math.radians(lng2 - lng1)
    a = math.sin(d_phi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(d_lambda / 2) ** 2
    return round(2 * earth_radius * math.atan2(math.sqrt(a), math.sqrt(1 - a)), 1)


def build_place_benchmark(
    place: PlaceProfile,
    reviews: Sequence[Review],
    *,
    window_months: int = 24,
    distance_meters: float | None = None,
) -> tuple[PlaceBenchmark, list[Review]]:
    """Calcula métricas de perfil + ritmo y respuestas del dueño + alerta de rachas."""
    flagged_reviews, burst_count, burst_alert = flag_suspicious_bursts(reviews)
    total = len(flagged_reviews)

    responded = [r for r in flagged_reviews if r.owner_response]
    owner_response_rate = round(100.0 * len(responded) / total, 1) if total else 0.0

    response_delays: list[float] = []
    for review in responded:
        pub = parse_iso_utc(review.published_at)
        ans = parse_iso_utc(review.owner_response_at)
        if pub is not None and ans is not None and ans >= pub:
            response_delays.append((ans - pub).total_seconds() / 86_400.0)

    avg_response_days = (
        round(sum(response_delays) / len(response_delays), 1) if response_delays else None
    )
    reviews_per_month = round(total / max(1, window_months), 2)

    benchmark = PlaceBenchmark(
        place=place,
        distance_meters=distance_meters,
        reviews_in_window=total,
        owner_response_rate=owner_response_rate,
        avg_owner_response_days=avg_response_days,
        reviews_per_month=reviews_per_month,
        suspicious_burst_count=burst_count,
        suspicious_burst_alert=burst_alert,
    )
    return benchmark, flagged_reviews


def build_group_summary(
    *,
    pyme_type: str,
    city: str,
    competitors: Sequence[PlaceBenchmark],
    client_benchmark: PlaceBenchmark | None = None,
) -> CompetitorGroupSummary:
    """Genera resumen comparativo accionable del perfil de Maps frente a los competidores."""
    n = len(competitors)
    if n == 0:
        return CompetitorGroupSummary(
            pyme_type=pyme_type,
            city=city,
            total_competitors=0,
            total_reviews_in_window=0,
        )

    avg_rating = round(sum(c.place.rating for c in competitors) / n, 2)
    avg_photos = round(sum(c.place.photos_count for c in competitors) / n, 1)
    avg_reviews = round(sum(c.place.reviews_count for c in competitors) / n, 1)
    avg_resp_rate = round(sum(c.owner_response_rate for c in competitors) / n, 1)
    pct_web = round(100.0 * sum(1 for c in competitors if c.place.website) / n, 1)
    pct_hours = round(100.0 * sum(1 for c in competitors if c.place.opening_hours) / n, 1)
    total_reviews_window = sum(c.reviews_in_window for c in competitors)
    suspicious_places = [c.place.name for c in competitors if c.suspicious_burst_count > 0]

    highlights: list[str] = []
    if client_benchmark is not None:
        cp = client_benchmark.place
        if cp.photos_count < avg_photos:
            highlights.append(
                f"Fotos en perfil: tus competidores tienen en promedio {avg_photos:.0f} fotos "
                f"y tu local tiene {cp.photos_count}."
            )
        if not cp.website and pct_web > 0:
            highlights.append(
                f"Sitio web: el {pct_web:.0f}% de tus competidores declara web en Maps "
                "y tu ficha no tiene sitio configurado."
            )
        if not cp.opening_hours and pct_hours > 0:
            highlights.append(
                f"Horario: el {pct_hours:.0f}% de tus competidores publica horarios en Maps "
                "y tu ficha no los muestra."
            )
        if client_benchmark.owner_response_rate < avg_resp_rate:
            highlights.append(
                f"Respuesta a reseñas: respondes el {client_benchmark.owner_response_rate:.1f}% "
                f"frente al {avg_resp_rate:.1f}% promedio de la competencia."
            )
    else:
        highlights.append(
            f"Benchmark local ({n} competidores): rating promedio {avg_rating}/5, "
            f"{avg_photos:.0f} fotos promedio, {avg_reviews:.0f} reseñas totales promedio y "
            f"{avg_resp_rate:.1f}% de respuesta del dueño."
        )
        highlights.append(
            f"Presencia en ficha: {pct_web:.0f}% tiene sitio web y "
            f"{pct_hours:.0f}% publica horarios completos."
        )

    if suspicious_places:
        highlights.append(
            "Alerta de calidad: se detectaron rachas sospechosas de reseñas 5★ en "
            f"{', '.join(suspicious_places)}."
        )

    return CompetitorGroupSummary(
        pyme_type=pyme_type,
        city=city,
        total_competitors=n,
        total_reviews_in_window=total_reviews_window,
        avg_rating=avg_rating,
        avg_photos_count=avg_photos,
        avg_reviews_count=avg_reviews,
        avg_owner_response_rate=avg_resp_rate,
        pct_with_website=pct_web,
        pct_with_opening_hours=pct_hours,
        profile_gap_highlights=highlights,
        suspicious_places=suspicious_places,
    )
