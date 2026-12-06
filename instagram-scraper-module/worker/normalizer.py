"""Normalización estricta de resultados de Apify al esquema JSON v1.0."""

from __future__ import annotations

import re
import unicodedata
from datetime import datetime, timezone
from typing import Any, Literal, Mapping

SCHEMA_VERSION = "1.0"
PostType = Literal["reel", "carousel", "image"]
VALID_POST_TYPES: frozenset[str] = frozenset({"reel", "carousel", "image"})
REEL_ACTOR_ID = "apify/instagram-reel-scraper"
POST_ACTOR_ID = "apify/instagram-scraper"

_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_SHORTCODE_URL_RE = re.compile(r"instagram\.com/(?:p|reel|reels|tv)/([A-Za-z0-9_-]+)")
_HASHTAG_RE = re.compile(r"#([^\s#.,!?;:()\[\]{}\"'/\\]+)")
_INSTAGRAM_PROFILE_URL_RE = re.compile(
    r"^(?:https?://)?(?:www\.)?instagram\.com/([^/?#]+)",
    re.IGNORECASE,
)
_SAFE_PATH_SEGMENT_RE = re.compile(r"[^A-Za-z0-9._-]+")
_ISO_UTC_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")


def slugify(value: str) -> str:
    """Normaliza un texto a minúsculas, sin tildes y con guiones bajos.

    Ejemplo:
        "Viña del Mar" -> "vina_del_mar"
        "Santiago" -> "santiago"
    """
    if not isinstance(value, str):
        raise ValueError("El valor a slugificar debe ser una cadena de texto.")

    trimmed = value.strip().lower()
    decomposed = unicodedata.normalize("NFKD", trimmed)
    without_accents = "".join(
        ch for ch in decomposed if unicodedata.category(ch) != "Mn"
    )
    slug = _NON_ALNUM_RE.sub("_", without_accents).strip("_")
    if not slug:
        raise ValueError(f"No se pudo generar un slug válido para: {value!r}")
    return slug


def build_cache_key(pyme_type: str, city: str) -> str:
    """Genera la llave de caché determinista `{pyme_type}__{city}`."""
    return f"{slugify(pyme_type)}__{slugify(city)}"


def normalize_handle(handle: str) -> str:
    """Limpia un `@handle` o URL de perfil de Instagram a un username seguro."""
    if not isinstance(handle, str):
        raise ValueError("El handle de Instagram debe ser una cadena de texto.")

    cleaned = handle.strip()
    match = _INSTAGRAM_PROFILE_URL_RE.match(cleaned)
    if match:
        cleaned = match.group(1)

    cleaned = cleaned.lstrip("@").strip("/").lower()
    if not cleaned or cleaned in {".", ".."}:
        raise ValueError(f"Handle de Instagram inválido: {handle!r}")
    return cleaned


def sanitize_path_segment(value: str) -> str:
    """Sanitiza un segmento de ruta para evitar path traversal o caracteres inválidos."""
    cleaned = _SAFE_PATH_SEGMENT_RE.sub("_", value.strip()).strip("._")
    if not cleaned or cleaned in {".", ".."}:
        raise ValueError(f"Segmento de ruta inválido: {value!r}")
    return cleaned


def safe_non_negative_int(value: Any) -> int:
    """Convierte métricas nulas, inválidas o negativas a 0 entero."""
    if value is None or isinstance(value, bool):
        return 0
    try:
        numeric = int(float(value))
    except (TypeError, ValueError):
        return 0
    return numeric if numeric > 0 else 0


def _first_present(raw_item: Mapping[str, Any], keys: tuple[str, ...]) -> Any:
    for key in keys:
        if key in raw_item and raw_item[key] is not None:
            return raw_item[key]
    return None


def normalize_post_type(raw_item: Mapping[str, Any], source_actor: str) -> PostType:
    """Mapea estrictamente tipos de Instagram a 'reel', 'carousel' o 'image'."""
    raw_type = str(
        raw_item.get("type")
        or raw_item.get("__typename")
        or raw_item.get("mediaType")
        or ""
    ).strip().lower()
    product_type = str(raw_item.get("productType") or "").strip().lower()

    if (
        source_actor == REEL_ACTOR_ID
        or raw_type in {"video", "clips", "clip", "reel", "reels", "graphvideo", "igtv"}
        or product_type in {"clips", "reel", "reels"}
        or raw_item.get("isVideo") is True
    ):
        return "reel"

    child_posts = raw_item.get("childPosts")
    if raw_type in {"sidecar", "graphsidecar", "carousel", "album"} or (
        isinstance(child_posts, list) and len(child_posts) > 0
    ):
        return "carousel"

    return "image"


def normalize_timestamp(
    value: Any,
    fallback: datetime | None = None,
) -> str:
    """Estandariza fechas (ISO, Unix s/ms, datetime) a ISO-8601 UTC (`...Z`)."""
    dt: datetime | None = None

    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        epoch = float(value)
        if epoch > 1e11:
            epoch /= 1000.0
        dt = datetime.fromtimestamp(epoch, tz=timezone.utc)
    elif isinstance(value, str) and value.strip():
        text = value.strip()
        if text.isdigit():
            epoch = float(text)
            if epoch > 1e11:
                epoch /= 1000.0
            dt = datetime.fromtimestamp(epoch, tz=timezone.utc)
        else:
            iso_candidate = text[:-1] + "+00:00" if text.endswith("Z") else text
            try:
                dt = datetime.fromisoformat(iso_candidate)
            except ValueError:
                dt = None

    if dt is None:
        dt = fallback or datetime.now(timezone.utc)

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)

    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def extract_shortcode(raw_item: Mapping[str, Any]) -> str:
    """Extrae el shortcode del post o reel desde campos conocidos o su URL."""
    for key in ("shortCode", "shortcode", "code"):
        candidate = raw_item.get(key)
        if isinstance(candidate, str) and candidate.strip():
            return sanitize_path_segment(candidate)

    url = raw_item.get("url")
    if isinstance(url, str):
        match = _SHORTCODE_URL_RE.search(url)
        if match:
            return sanitize_path_segment(match.group(1))

    fallback_id = raw_item.get("id")
    if fallback_id is not None and str(fallback_id).strip():
        return sanitize_path_segment(str(fallback_id))

    raise ValueError("El ítem de Apify no contiene shortcode, url válida ni id.")


def extract_url(raw_item: Mapping[str, Any], shortcode: str) -> str:
    """Retorna la URL del post o construye la URL canónica a partir del shortcode."""
    url = raw_item.get("url")
    if isinstance(url, str) and url.strip():
        return url.strip()
    return f"https://www.instagram.com/p/{shortcode}/"


def extract_display_url(raw_item: Mapping[str, Any]) -> str | None:
    """Obtiene la URL de la miniatura/imagen principal del post."""
    for key in (
        "displayUrl",
        "display_url",
        "thumbnailUrl",
        "thumbnail_url",
        "imageUrl",
        "previewUrl",
    ):
        value = raw_item.get(key)
        if isinstance(value, str) and value.strip().startswith(("http://", "https://")):
            return value.strip()

    images = raw_item.get("images")
    if isinstance(images, list):
        for img in images:
            if isinstance(img, str) and img.strip().startswith(("http://", "https://")):
                return img.strip()

    return None


def clean_caption(raw_item: Mapping[str, Any]) -> str:
    """Limpia el texto del caption sin guardar estructuras crudas."""
    raw_caption = raw_item.get("caption")
    if isinstance(raw_caption, dict):
        raw_caption = raw_caption.get("text")
    if not isinstance(raw_caption, str):
        return ""
    cleaned = raw_caption.replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "")
    return cleaned.strip()


def extract_hashtags(raw_item: Mapping[str, Any], caption: str) -> list[str]:
    """Extrae y normaliza hashtags en minúsculas sin el prefijo `#`."""
    candidates: list[str] = []
    raw_hashtags = raw_item.get("hashtags")
    if isinstance(raw_hashtags, list):
        for tag in raw_hashtags:
            if isinstance(tag, str):
                candidates.append(tag)

    if not candidates and caption:
        candidates.extend(_HASHTAG_RE.findall(caption))

    seen: set[str] = set()
    normalized: list[str] = []
    for tag in candidates:
        clean_tag = tag.strip().lstrip("#").lower()
        if clean_tag and clean_tag not in seen:
            seen.add(clean_tag)
            normalized.append(clean_tag)
    return normalized


def compute_ratios(likes: int, comments: int, shares: int, views: int) -> tuple[float, float]:
    """Calcula comment_to_like_ratio y share_rate protegiendo divisiones por cero."""
    comment_to_like_ratio = round(comments / likes, 4) if likes > 0 else 0.0
    share_rate = round(shares / views, 4) if views > 0 else 0.0
    return comment_to_like_ratio, share_rate


def normalize_metrics(raw_item: Mapping[str, Any]) -> dict[str, int | float]:
    """Genera el objeto `metrics` sin ningún campo null/None."""
    likes = safe_non_negative_int(
        _first_present(raw_item, ("likesCount", "likes", "likeCount"))
    )
    comments = safe_non_negative_int(
        _first_present(raw_item, ("commentsCount", "comments", "commentCount"))
    )
    shares = safe_non_negative_int(
        _first_present(
            raw_item,
            ("sharesCount", "shares", "shareCount", "reshareCount", "sendCount"),
        )
    )
    views = safe_non_negative_int(
        _first_present(
            raw_item,
            (
                "videoPlayCount",
                "viewsCount",
                "playCount",
                "videoViewCount",
                "views",
                "viewCount",
            ),
        )
    )
    comment_to_like_ratio, share_rate = compute_ratios(likes, comments, shares, views)

    return {
        "likes": likes,
        "comments": comments,
        "shares": shares,
        "views": views,
        "comment_to_like_ratio": comment_to_like_ratio,
        "share_rate": share_rate,
    }


def normalize_post(
    raw_item: Mapping[str, Any],
    *,
    source_actor: str,
    local_media_path: str = "",
    fallback_timestamp: datetime | None = None,
) -> dict[str, Any]:
    """Transforma un ítem crudo de Apify al esquema estricto de post v1.0."""
    shortcode = extract_shortcode(raw_item)
    url = extract_url(raw_item, shortcode)
    post_type = normalize_post_type(raw_item, source_actor)
    published_at = normalize_timestamp(
        _first_present(raw_item, ("timestamp", "takenAt", "published_at", "publishedAt")),
        fallback=fallback_timestamp,
    )
    caption = clean_caption(raw_item)
    hashtags = extract_hashtags(raw_item, caption)
    metrics = normalize_metrics(raw_item)

    return {
        "source_actor": source_actor,
        "shortcode": shortcode,
        "url": url,
        "type": post_type,
        "published_at": published_at,
        "caption": caption,
        "hashtags": hashtags,
        "local_media_path": local_media_path,
        "metrics": metrics,
    }


def merge_normalized_posts(
    existing: Mapping[str, Any],
    incoming: Mapping[str, Any],
) -> dict[str, Any]:
    """Combina datos del mismo shortcode provenientes de scraper de posts y de reels."""
    existing_metrics = existing["metrics"]
    incoming_metrics = incoming["metrics"]

    likes = max(int(existing_metrics["likes"]), int(incoming_metrics["likes"]))
    comments = max(int(existing_metrics["comments"]), int(incoming_metrics["comments"]))
    shares = max(int(existing_metrics["shares"]), int(incoming_metrics["shares"]))
    views = max(int(existing_metrics["views"]), int(incoming_metrics["views"]))
    comment_to_like_ratio, share_rate = compute_ratios(likes, comments, shares, views)

    source_actor = (
        REEL_ACTOR_ID
        if REEL_ACTOR_ID in (existing["source_actor"], incoming["source_actor"])
        else str(existing["source_actor"])
    )
    post_type: PostType = (
        "reel"
        if "reel" in (existing["type"], incoming["type"])
        else existing["type"]
    )

    caption = str(existing["caption"] or incoming["caption"])
    merged_hashtags: list[str] = []
    seen_tags: set[str] = set()
    for tag in list(existing["hashtags"]) + list(incoming["hashtags"]):
        if tag not in seen_tags:
            seen_tags.add(tag)
            merged_hashtags.append(tag)

    return {
        "source_actor": source_actor,
        "shortcode": str(existing["shortcode"]),
        "url": str(existing["url"] or incoming["url"]),
        "type": post_type,
        "published_at": str(existing["published_at"] or incoming["published_at"]),
        "caption": caption,
        "hashtags": merged_hashtags,
        "local_media_path": str(
            existing["local_media_path"] or incoming["local_media_path"]
        ),
        "metrics": {
            "likes": likes,
            "comments": comments,
            "shares": shares,
            "views": views,
            "comment_to_like_ratio": comment_to_like_ratio,
            "share_rate": share_rate,
        },
    }


def build_business_entry(
    *,
    ig_handle: str,
    name: str | None = None,
    followers_count: int = 0,
    is_user_owned: bool = False,
    posts: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Construye una entrada normalizada de negocio para `businesses`."""
    normalized_handle = normalize_handle(ig_handle)
    clean_name = (name or "").strip() or normalized_handle
    return {
        "ig_handle": normalized_handle,
        "name": clean_name,
        "followers_count": safe_non_negative_int(followers_count),
        "is_user_owned": bool(is_user_owned),
        "posts": list(posts or []),
    }


def build_dataset(
    *,
    pyme_type: str,
    city: str,
    businesses: list[dict[str, Any]],
    generated_at: datetime | None = None,
) -> dict[str, Any]:
    """Ensambla el documento JSON normalizado v1.0 completo."""
    slug_pyme = slugify(pyme_type)
    slug_city = slugify(city)
    total_posts = sum(len(business.get("posts", [])) for business in businesses)

    dataset = {
        "schema_version": SCHEMA_VERSION,
        "metadata": {
            "pyme_type": slug_pyme,
            "city": slug_city,
            "generated_at": normalize_timestamp(generated_at or datetime.now(timezone.utc)),
            "total_businesses": len(businesses),
            "total_posts": total_posts,
        },
        "businesses": businesses,
    }
    validate_dataset_v1(dataset)
    return dataset


def validate_dataset_v1(dataset: Mapping[str, Any]) -> None:
    """Valida estrictamente que un dataset cumpla con el esquema JSON v1.0."""
    if dataset.get("schema_version") != SCHEMA_VERSION:
        raise ValueError(
            f"schema_version inválido: esperado {SCHEMA_VERSION!r}, recibido {dataset.get('schema_version')!r}"
        )

    metadata = dataset.get("metadata")
    if not isinstance(metadata, Mapping):
        raise ValueError("metadata debe ser un objeto.")

    for key in ("pyme_type", "city", "generated_at"):
        if not isinstance(metadata.get(key), str) or not metadata[key]:
            raise ValueError(f"metadata.{key} debe ser una cadena no vacía.")

    if not _ISO_UTC_RE.match(metadata["generated_at"]):
        raise ValueError(
            f"metadata.generated_at debe estar en ISO-8601 UTC: {metadata['generated_at']!r}"
        )

    businesses = dataset.get("businesses")
    if not isinstance(businesses, list):
        raise ValueError("businesses debe ser una lista.")

    if metadata.get("total_businesses") != len(businesses):
        raise ValueError("metadata.total_businesses no coincide con len(businesses).")

    counted_posts = 0
    required_post_keys = {
        "source_actor",
        "shortcode",
        "url",
        "type",
        "published_at",
        "caption",
        "hashtags",
        "local_media_path",
        "metrics",
    }
    required_metric_keys = {
        "likes",
        "comments",
        "shares",
        "views",
        "comment_to_like_ratio",
        "share_rate",
    }

    for business in businesses:
        if not isinstance(business, Mapping):
            raise ValueError("Cada negocio en businesses debe ser un objeto.")
        if not isinstance(business.get("ig_handle"), str) or not business["ig_handle"]:
            raise ValueError("business.ig_handle debe ser una cadena no vacía.")
        if not isinstance(business.get("name"), str) or not business["name"]:
            raise ValueError("business.name debe ser una cadena no vacía.")
        if not isinstance(business.get("is_user_owned"), bool):
            raise ValueError("business.is_user_owned debe ser booleano.")
        followers = business.get("followers_count", 0)
        if followers is None or isinstance(followers, bool) or not isinstance(followers, int) or followers < 0:
            raise ValueError(f"business.followers_count debe ser int >= 0, recibido {followers!r}")

        posts = business.get("posts")
        if not isinstance(posts, list):
            raise ValueError("business.posts debe ser una lista.")

        counted_posts += len(posts)
        for post in posts:
            if not isinstance(post, Mapping):
                raise ValueError("Cada post debe ser un objeto.")
            if set(post.keys()) != required_post_keys:
                raise ValueError(
                    f"Claves de post inválidas: {set(post.keys())!r} != {required_post_keys!r}"
                )
            if post["type"] not in VALID_POST_TYPES:
                raise ValueError(f"Tipo de post inválido: {post['type']!r}")
            if not _ISO_UTC_RE.match(str(post["published_at"])):
                raise ValueError(
                    f"post.published_at debe estar en ISO-8601 UTC: {post['published_at']!r}"
                )
            if not isinstance(post["hashtags"], list) or not all(
                isinstance(tag, str) for tag in post["hashtags"]
            ):
                raise ValueError("post.hashtags debe ser una lista de strings.")

            metrics = post["metrics"]
            if not isinstance(metrics, Mapping) or set(metrics.keys()) != required_metric_keys:
                raise ValueError(f"Claves de metrics inválidas: {metrics!r}")

            for int_key in ("likes", "comments", "shares", "views"):
                val = metrics[int_key]
                if val is None or isinstance(val, bool) or not isinstance(val, int) or val < 0:
                    raise ValueError(f"metrics.{int_key} debe ser int >= 0, recibido {val!r}")

            for float_key in ("comment_to_like_ratio", "share_rate"):
                val = metrics[float_key]
                if val is None or isinstance(val, bool) or not isinstance(val, (int, float)) or val < 0:
                    raise ValueError(f"metrics.{float_key} debe ser float >= 0, recibido {val!r}")

    if metadata.get("total_posts") != counted_posts:
        raise ValueError("metadata.total_posts no coincide con el total de posts.")
