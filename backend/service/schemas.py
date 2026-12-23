"""Pydantic v2 response models for the API's OpenAPI document.

These models are used by the routes to build responses and by the OpenAPI hook
in ``service/main.py`` so it can reference named components instead of emitting
inline schemas. Deliberately imports only ``typing`` and ``pydantic`` so this module
stays free of ``service.main`` and ``common.config``.
"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class JSONAPIVersion(BaseModel):
    """The ``jsonapi`` member shared by every JSON:API document."""

    model_config = ConfigDict(populate_by_name=True)

    version: str = Field(description="JSON:API version this document conforms to.")


class JournalAttributes(BaseModel):
    """The ``attributes`` object of a ``journals`` resource."""

    model_config = ConfigDict(populate_by_name=True)

    title: str = Field(description="Journal record title.")
    authors: str = Field(description="Author list as harvested.")
    abstract: str = Field(description="Abstract or description text.")
    url: str = Field(description="Canonical URL of the record.")
    date: str = Field(description="Publication or issue date.")


class JournalResourceMeta(BaseModel):
    """The ``meta`` object of a ``journals`` resource."""

    model_config = ConfigDict(populate_by_name=True)

    rank: int = Field(
        description="Dense rank in the whole filtered set, continuing across pages."
    )
    score: float = Field(description="Similarity score; higher means closer.")


class JournalResourceLinks(BaseModel):
    """The ``links`` object of a ``journals`` resource."""

    model_config = ConfigDict(populate_by_name=True)

    self: str = Field(description="Link to this resource.")


class JournalResource(BaseModel):
    """One ``journals`` resource in the ``data`` array."""

    model_config = ConfigDict(populate_by_name=True)

    type: Literal["journals"] = Field(
        description="Resource type; always ``journals``."
    )
    id: str = Field(description="Stable record identity.")
    attributes: JournalAttributes = Field(description="Record attributes.")
    meta: JournalResourceMeta = Field(description="Rank and similarity score.")
    links: JournalResourceLinks = Field(description="Resource links.")


class CollectionLinks(BaseModel):
    """The top-level ``links`` object of a collection document."""

    model_config = ConfigDict(populate_by_name=True)

    self: str = Field(description="Link to this page.")
    first: str = Field(description="Link to the first page.")
    last: str = Field(description="Link to the last page.")
    prev: str | None = Field(description="Link to the previous page, or null.")
    next: str | None = Field(description="Link to the next page, or null.")


class PageMeta(BaseModel):
    """The ``page`` object inside ``meta``."""

    model_config = ConfigDict(populate_by_name=True)

    size: int = Field(description="Requested page size.")
    number: int = Field(description="Requested page number.")
    total: int = Field(description="Size of the filtered result set.")


class JournalsMeta(BaseModel):
    """The top-level ``meta`` object of a journals collection."""

    model_config = ConfigDict(populate_by_name=True)

    query: str = Field(description="The query after trimming.")
    threshold: float = Field(description="Minimum similarity applied.")
    status: Literal["full", "list_only", "no_results"] = Field(
        description="Whether a summary was produced or why it was not."
    )
    summary: str | None = Field(description="AI summary, or null.")
    summary_error: str | None = Field(description="Summary failure reason, or null.")
    best_score: float | None = Field(
        description="Best similarity found when nothing passed the threshold."
    )
    guidance: list[str] = Field(description="Human-readable guidance lines.")
    page: PageMeta = Field(description="Pagination details.")


class JournalsDocument(BaseModel):
    """The ``200`` body of ``GET /api/v1/journals``."""

    model_config = ConfigDict(populate_by_name=True)

    jsonapi: JSONAPIVersion = Field(description="JSON:API version object.")
    links: CollectionLinks = Field(description="Collection links.")
    meta: JournalsMeta = Field(description="Collection metadata.")
    data: list[JournalResource] = Field(description="The page's journals resources.")


class JSONAPIErrorSource(BaseModel):
    """The ``source`` object of an error."""

    model_config = ConfigDict(populate_by_name=True)

    pointer: str | None = Field(
        default=None, description="JSON pointer to the offending value."
    )
    header: str | None = Field(
        default=None, description="Name of the offending header."
    )


class JSONAPIErrorMeta(BaseModel):
    """The ``meta`` object of an error."""

    model_config = ConfigDict(populate_by_name=True)

    request_id: str = Field(description="Request identifier for correlation.")


class JSONAPIError(BaseModel):
    """One entry in the ``errors`` array."""

    model_config = ConfigDict(populate_by_name=True)

    status: str = Field(description="HTTP status code as a string.")
    code: str = Field(description="Machine-readable error code.")
    title: str = Field(description="Short human-readable summary.")
    detail: str = Field(description="Human-readable explanation.")
    source: JSONAPIErrorSource | None = Field(
        default=None, description="Where the error originated, or null."
    )
    meta: JSONAPIErrorMeta | None = Field(
        default=None, description="Error metadata, or null."
    )


class JSONAPIErrorResponse(BaseModel):
    """The JSON:API error body returned on 4xx and 5xx responses."""

    model_config = ConfigDict(populate_by_name=True)

    jsonapi: JSONAPIVersion = Field(description="JSON:API version object.")
    errors: list[JSONAPIError] = Field(description="The errors that occurred.")


class HealthResponse(BaseModel):
    """The ``200`` body of ``GET /health``."""

    model_config = ConfigDict(populate_by_name=True)

    status: Literal["ok"] = Field(description="Always ``ok`` when serving.")
    version: str = Field(description="Application version.")
    uptime_s: float | None = Field(description="Process uptime in seconds.")


class ReadyResponse(BaseModel):
    """The ``200`` and ``503`` body of ``GET /ready``."""

    model_config = ConfigDict(populate_by_name=True)

    status: Literal["ok", "not_ready"] = Field(
        description="Readiness status; ``not_ready`` accompanies a 503."
    )
    documents: int = Field(description="Row count in the collection.")
    metric: str | None = Field(description="Collection distance metric, or null.")
    model: str = Field(description="Configured embedding model name.")
    max_seq_length: int | None = Field(
        description="Window encode() truncates at, or null when unset."
    )
    max_position_embeddings: int | None = Field(
        description="Encoder positional budget, or null when unset."
    )
    embed_dtype: str | None = Field(
        description="Weight dtype this process requested, or null when unset."
    )
    embed_max_seq_length: int | None = Field(
        description="Token window this process requested; 0 means the model's own."
    )
    collection_embed_dtype: str | None = Field(
        description="Weight dtype recorded in the collection, or null when unset."
    )
    collection_embed_max_seq_length: int | None = Field(
        description="Token window recorded in the collection, or null when unset."
    )
    version: str = Field(description="Application version.")
    uptime_s: float | None = Field(description="Process uptime in seconds.")
    llm_configured: bool = Field(description="Whether an LLM summary is configured.")
    last_ingest: dict | None = Field(description="Summary of the last successful run.")
    oai_sync_failure: dict | None = Field(
        description="Blocked OAI sync record, or null."
    )
    problems: list[str] = Field(description="Readiness problems found.")
