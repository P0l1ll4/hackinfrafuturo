"""Emparejamiento determinista entre el nombre que da el cliente y las fichas de Google Maps."""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Literal

from rapidfuzz import fuzz

from app.modules.gmaps.normalizer import (
    CATEGORY_RULES,
    is_matching_category,
    normalize_text,
    resolve_rubro_key,
)
from app.modules.gmaps.schemas import GmapsClientMatchResult, MatchCandidate, PlaceProfile

CATEGORY_BONUS = 10.0
CATEGORY_PENALTY = 15.0
PROXIMITY_BONUS = 5.0
MAX_CANDIDATES = 3

_ARTICLES = frozenset({"el", "la", "los", "las", "de", "del", "y", "e", "en", "un", "una", "al"})
_GENERIC_WORDS = frozenset(
    {
        "veterinaria",
        "veterinario",
        "veterinarias",
        "clinica",
        "centro",
        "hospital",
        "consulta",
        "consultorio",
        "tienda",
        "local",
        "sucursal",
        "spa",
        "ltda",
    }
)
_CHOICE_NUMBER_RE = re.compile(r"(?:(?:la|el|opcion|numero|nro|n)\s*)?(\d{1,2})\s*[.)]?")

MatchStatus = Literal["ok", "ambiguous", "not_found"]


class ClientNotConfirmedError(Exception):
    """La pyme cliente no quedó confirmada en Maps: hay que preguntarle antes de analizar."""

    def __init__(self, result: GmapsClientMatchResult) -> None:
        super().__init__(result.message)
        self.result = result


def _words(value: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", normalize_text(value))


def clean_business_name(name: str, pyme_type: str = "") -> str:
    """Deja solo las palabras distintivas del nombre; si no queda ninguna, usa el nombre entero."""
    words = _words(name)
    drop = _ARTICLES | _GENERIC_WORDS | set(_words(pyme_type))
    return " ".join(w for w in words if w not in drop) or " ".join(words)


def name_similarity(a: str, b: str) -> float:
    # token_set_ratio da 100 si un nombre contiene al otro; token_sort_ratio castiga
    # las palabras de más. El promedio evita que "Patitas" empate con "Patitas Pet Shop".
    return (fuzz.token_set_ratio(a, b) + fuzz.token_sort_ratio(a, b)) / 2


def location_key(location: str) -> str:
    return normalize_text(location.split(",")[0])


def score_candidate(
    client_name: str,
    place: PlaceProfile,
    *,
    pyme_type: str,
    location: str | None = None,
) -> float:
    """Similitud del nombre + categoría (solo rubros con reglas) + dirección dada por el cliente."""
    score = name_similarity(
        clean_business_name(client_name, pyme_type),
        clean_business_name(place.name, pyme_type),
    )
    # Sin reglas para el rubro, la categoría de Maps no es confiable: no suma ni resta.
    if place.categories and resolve_rubro_key(pyme_type) in CATEGORY_RULES:
        if is_matching_category(pyme_type, place.categories, place.name):
            score += CATEGORY_BONUS
        else:
            score -= CATEGORY_PENALTY
    # La ciudad no suma: la búsqueda ya está filtrada por ciudad.
    key = location_key(location) if location else ""
    if key and place.address and key in normalize_text(place.address):
        score += PROXIMITY_BONUS
    return round(max(0.0, min(100.0, score)), 1)


def rank_candidates(
    client_name: str,
    places: Sequence[PlaceProfile],
    *,
    pyme_type: str,
    location: str | None = None,
) -> list[MatchCandidate]:
    candidates = [
        MatchCandidate(
            place_id=p.place_id,
            name=p.name,
            address=p.address,
            rating=p.rating,
            score=score_candidate(client_name, p, pyme_type=pyme_type, location=location),
        )
        for p in places
    ]
    return sorted(candidates, key=lambda c: (-c.score, c.name, c.place_id))


def _pick(scores: Sequence[float], *, high: float, min_margin: float) -> bool:
    if not scores or scores[0] < high:
        return False
    return len(scores) == 1 or scores[0] - scores[1] >= min_margin


def decide_match(
    ranked: Sequence[MatchCandidate],
    *,
    high: float,
    min_margin: float,
    low: float,
) -> tuple[MatchStatus, list[MatchCandidate]]:
    """`ok` con el elegido, `ambiguous` con hasta 3 opciones o `not_found` sin opciones."""
    if not ranked or ranked[0].score < low:
        return "not_found", []
    if _pick([c.score for c in ranked], high=high, min_margin=min_margin):
        return "ok", [ranked[0]]
    return "ambiguous", [c for c in ranked if c.score >= low][:MAX_CANDIDATES]


def resolve_choice(
    choice: str,
    candidates: Sequence[MatchCandidate],
    *,
    high: float,
    min_margin: float,
) -> str | None:
    """place_id elegido por el cliente ("2", "la de Reñaca", el nombre) o None si no calza."""
    text = normalize_text(choice)
    if number := _CHOICE_NUMBER_RE.fullmatch(text):
        index = int(number.group(1))
        return candidates[index - 1].place_id if 1 <= index <= len(candidates) else None

    # Nombre y dirección por separado: la ciudad suele repetirse en todas las direcciones.
    query = clean_business_name(choice)
    scored = sorted(
        (
            (
                max(
                    fuzz.token_set_ratio(query, clean_business_name(c.name)),
                    fuzz.token_set_ratio(query, normalize_text(c.address or "")),
                ),
                c,
            )
            for c in candidates
        ),
        key=lambda pair: -pair[0],
    )
    if _pick([s for s, _ in scored], high=high, min_margin=min_margin):
        return scored[0][1].place_id
    return None
