"""Catalog metadata contract for the configured Enrooted Context evidence profile."""

from typing import Literal

from pydantic import BaseModel, ConfigDict


class _Metadata(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False)


class Source(_Metadata):
    id: str
    name: str
    title: str


class ListedSource(Source):
    description: str | None = None
    description_complete: bool = True
    title_complete: bool = True


class FoundSource(Source):
    summary: str | None = None
    use_for: str | None = None
    does_not_cover: list[str] | None = None
    content_languages: list[str]
    topics: list[str] = []
    example_questions: list[str] = []
    searchable: bool
    not_searchable_reason: (
        Literal["not_configured", "unavailable", "outside_indexes", "not_permitted"] | None
    ) = None
    score: float | None = None
    matched: list[str] = []
    shortened: bool = False


class Page(_Metadata):
    continued: bool = False
    more_available: bool
    next_cursor: str | None = None


class ListedCatalog(Page):
    knowledge_bases: list[ListedSource]


class FoundCatalog(Page):
    knowledge_bases: list[FoundSource]
    query: str
    catalog_truncated: bool = False
    notice: str = ""
