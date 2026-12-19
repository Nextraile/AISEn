"""JSON:API 1.1 query parameter binding for the journals collection."""

from fastapi import Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from common.config import SETTINGS
from service.jsonapi.errors import journal_query_error

# Read from `SETTINGS` at import so a module reload with a new environment
# rebuilds `JournalParams` with the new bounds.
_THRESHOLD_DEFAULT = SETTINGS.threshold_default
_THRESHOLD_MIN = SETTINGS.threshold_min
_THRESHOLD_MAX = SETTINGS.threshold_max


class JournalParams(BaseModel):
    model_config = ConfigDict(populate_by_name=True, str_strip_whitespace=True)

    q: str = Field(
        ..., alias="filter[q]", min_length=1, max_length=512,
        description="Free-text search query (Indonesian or English).",
    )
    threshold: float = Field(
        default=_THRESHOLD_DEFAULT,
        alias="filter[threshold]",
        ge=_THRESHOLD_MIN,
        le=_THRESHOLD_MAX,
        description=(
            "Minimum similarity (1 - cosine distance). Higher = stricter."
        ),
    )
    size: int = Field(
        default=10, alias="page[size]", ge=1, le=SETTINGS.n_results,
        description="Page size, 1..SEARCH_N_RESULTS.",
    )
    number: int = Field(
        default=1, alias="page[number]", ge=1,
        description="1-based page number.",
    )


_JOURNAL_PARAM_ALIASES = tuple(
    field.alias for field in JournalParams.model_fields.values()
)


def bind_journals_params(request: Request) -> JournalParams | JSONResponse:
    """Bind `JournalParams` from the raw query string, or return the 422 response.

    FastAPI binds a `BaseModel` dependency as a body model, which ignores the
    field aliases and looks for `q` instead of `filter[q]`. Reading
    `request.query_params` directly keeps the aliases (and their validation)
    working.

    This runs inside the route body rather than as a `Depends`: Starlette does
    not reliably route an exception raised in a dependency through the
    registered handlers, so the outer middleware re-raises it and the catch-all
    turns it into a 500. Returning the error response here keeps the 422 on the
    path that does reach the client.
    """
    values = request.query_params
    try:
        return JournalParams.model_validate(
            {alias: values[alias] for alias in _JOURNAL_PARAM_ALIASES if alias in values}
        )
    except ValidationError as exc:
        error = exc.errors()[0]
        return journal_query_error(error["loc"], error["msg"])
