"""Detección determinista de marcas en un texto (sin IA, sin coste)."""

import re
import unicodedata
from dataclasses import dataclass


@dataclass(frozen=True)
class DetectedMention:
    brand: str
    is_own: bool
    position: int


def normalize(text: str) -> str:
    """Minúsculas y sin tildes: 'Zapatillas Ñandú' -> 'zapatillas nandu'."""
    decomposed = unicodedata.normalize("NFKD", text.lower())
    return "".join(c for c in decomposed if not unicodedata.combining(c))


def _first_index(text: str, terms: list[str]) -> int | None:
    indexes = []
    for term in terms:
        term = normalize(term).strip()
        if not term:
            continue
        # Palabra completa: "Nike" no debe coincidir dentro de "Nikerson".
        match = re.search(rf"(?<!\w){re.escape(term)}(?!\w)", text)
        if match:
            indexes.append(match.start())
    return min(indexes) if indexes else None


def detect(
    text: str, brand: str, aliases: list[str], competitors: list[str]
) -> list[DetectedMention]:
    """Devuelve las marcas que aparecen, ordenadas por su primera aparición en el texto."""
    normalized = normalize(text)
    candidates: list[tuple[str, bool, list[str]]] = [(brand, True, [brand, *aliases])]
    candidates += [(c, False, [c]) for c in competitors]

    found = []
    for name, is_own, terms in candidates:
        index = _first_index(normalized, terms)
        if index is not None:
            found.append((index, name, is_own))

    found.sort()
    return [
        DetectedMention(brand=name, is_own=is_own, position=pos)
        for pos, (_, name, is_own) in enumerate(found, start=1)
    ]


# Palabras que describen el tipo de negocio, no la marca: se ignoran al comparar nombres.
GENERIC_WORDS = {
    "clinica",
    "veterinaria",
    "veterinario",
    "hospital",
    "centro",
    "medico",
    "clinico",
    "tienda",
    "local",
    "spa",
    "ltda",
    "sa",
    "eirl",
    "integral",
    "de",
    "del",
    "la",
    "el",
    "los",
    "las",
    "y",
}


def _core(name: str) -> str:
    """'Clínica Veterinaria Alfa Canis SpA' -> 'alfacanis'."""
    words = re.findall(r"\w+", normalize(name))
    core = [w for w in words if w not in GENERIC_WORDS] or words
    return "".join(core)


def same_brand(a: str, b: str) -> bool:
    """¿Son la misma marca? 'MASVET' ~ 'Clínica Veterinaria MASVET', 'AlfaCanis' ~ 'Alfa Canis'."""
    ca, cb = _core(a), _core(b)
    if len(ca) < 4 or len(cb) < 4:
        return ca == cb
    return ca in cb or cb in ca


def merge_names(counts: dict[str, int]) -> dict[str, int]:
    """Agrupa variantes del mismo nombre y se queda con la más corta como nombre canónico."""
    merged: dict[str, int] = {}
    for name in sorted(counts, key=lambda n: len(n)):
        canonical = next((m for m in merged if same_brand(m, name)), None)
        if canonical is None:
            merged[name] = counts[name]
        else:
            merged[canonical] += counts[name]
    return dict(sorted(merged.items(), key=lambda kv: kv[1], reverse=True))
