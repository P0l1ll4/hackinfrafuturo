"""Modelos Pydantic v2 del módulo de Instagram (esquema JSON v1.0 y Cache-Aside)."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

CacheStatus = Literal["ready", "in_progress", "failed"]
PostType = Literal["reel", "carousel", "image"]
ScrapeMode = Literal["both", "posts", "reels"]


class CacheIndexEntry(BaseModel):
    pyme_type: str
    city: str
    status: CacheStatus
    file_path: str
    last_scraped_at: str | None = None
    expires_at: str | None = None


class PostMetrics(BaseModel):
    likes: int = Field(ge=0)
    comments: int = Field(ge=0)
    shares: int = Field(ge=0)
    views: int = Field(ge=0)
    comment_to_like_ratio: float = Field(ge=0.0)
    share_rate: float = Field(ge=0.0)


class NormalizedPost(BaseModel):
    source_actor: str
    shortcode: str
    url: str
    type: PostType
    published_at: str
    caption: str
    hashtags: list[str]
    local_media_path: str
    metrics: PostMetrics


class NormalizedBusiness(BaseModel):
    ig_handle: str
    name: str
    followers_count: int = Field(default=0, ge=0)
    is_user_owned: bool = False
    posts: list[NormalizedPost] = Field(default_factory=list)


class DatasetMetadata(BaseModel):
    pyme_type: str
    city: str
    generated_at: str
    total_businesses: int = Field(ge=0)
    total_posts: int = Field(ge=0)


class NormalizedDatasetV1(BaseModel):
    schema_version: Literal["1.0"] = "1.0"
    metadata: DatasetMetadata
    businesses: list[NormalizedBusiness]


class ScrapeRequest(BaseModel):
    pyme_type: str = Field(min_length=1, max_length=120, description="Rubro de la PyME")
    city: str = Field(min_length=1, max_length=120, description="Ciudad objetivo")
    mode: ScrapeMode = "both"
    wait_for_completion: bool = True


class ScrapeResponse(BaseModel):
    status: Literal["ready", "in_progress"]
    cache_hit: bool
    cache_key: str
    file_path: str
    cache_entry: CacheIndexEntry
    data: NormalizedDatasetV1 | None = None
    message: str | None = None
