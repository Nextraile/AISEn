"""JSON:API 1.1 protocol pieces for the journals collection.

Lives apart from `app.py` so the route handlers only hold search logic. The
module covers the wire format: error envelopes, media-type negotiation, query
parameter binding, resource ids and page links. Nothing here may import
`service.app`.
"""

import posixpath
import re
from urllib.parse import urlparse

from fastapi import Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from common.config import SETTINGS
from service.search.ranking import metadata_text

# Read from `SETTINGS` at import so a module reload with a new environment
# rebuilds `JournalParams` with the new bounds.
_THRESHOLD_DEFAULT = SETTINGS.threshold_default
_THRESHOLD_MIN = SETTINGS.threshold_min
_THRESHOLD_MAX = SETTINGS.threshold_max

_OAI_EPRINTS = re.compile(r"oai:eprints2\.undip\.ac\.id:(\d+)")

JSONAPI_MEDIA_TYPE = "application/vnd.api+json"
_ALLOWED_CONTENT_TYPE_PARAMS = {"ext", "profile"}


def error_response(
    status: int,
    code: str,
    title: str,
    detail: str,
    source: dict | None,
    request_id: str | None = None,
    headers: dict | None = None,
) -> JSONResponse:
    """Build the JSON:API error envelope. `data` and `errors` never coexist."""
    error = {
        "status": str(status),
        "code": code,
        "title": title,
        "detail": detail,
    }
    if source is not None:
        error["source"] = source
    if request_id is not None:
        error["meta"] = {"request_id": request_id}
    response_headers = dict(headers or {})
    if request_id is not None:
        response_headers["X-Request-ID"] = request_id
    return JSONResponse(
        status_code=status,
        content={"jsonapi": {"version": "1.1"}, "errors": [error]},
        headers=response_headers or None,
        media_type=JSONAPI_MEDIA_TYPE,
    )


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


def _parse_media_type(value: str) -> tuple[str, dict[str, str]]:
    """Split a media type into its lowercased base and its parameters."""
    base, *params = [part.strip() for part in value.split(";")]
    parsed: dict[str, str] = {}
    for param in params:
        if not param:
            continue
        key, _, val = param.partition("=")
        parsed[key.strip().lower()] = val.strip().strip('"')
    return base.lower(), parsed


class MediaTypeError(Exception):
    def __init__(self, response: JSONResponse) -> None:
        self.response = response


def media_error(
    status: int, code: str, title: str, detail: str, parameter: str, name: str
) -> MediaTypeError:
    return MediaTypeError(
        error_response(status, code, title, detail, {"header": f"{parameter}: {name}"})
    )


def check_media_types(request: Request) -> None:
    """415 on unusable request `Content-Type`, 406 on unusable `Accept`."""
    content_type = request.headers.get("content-type")
    if content_type:
        base, params = _parse_media_type(content_type)
        if base == JSONAPI_MEDIA_TYPE:
            extra = set(params) - _ALLOWED_CONTENT_TYPE_PARAMS
            if extra:
                raise media_error(
                    415,
                    "unsupported_media_type",
                    "Unsupported Media Type",
                    "Parameter Content-Type tidak didukung.",
                    "header",
                    "Content-Type",
                )

    accept = request.headers.get("accept")
    if accept:
        usable = False
        for item in accept.split(","):
            base, params = _parse_media_type(item)
            if base == JSONAPI_MEDIA_TYPE:
                # A JSON:API instance is unusable when it carries any
                # parameter other than `ext` or `profile`; an unusable one is
                # simply skipped, so the header may still be satisfiable by
                # another instance or an alternative type.
                if not (set(params) - _ALLOWED_CONTENT_TYPE_PARAMS):
                    usable = True
                    break
            elif base in ("*/*", "application/*", "application/json"):
                usable = True
                break
        if not usable:
            raise media_error(
                406,
                "not_acceptable",
                "Not Acceptable",
                "Header Accept tidak dapat dipenuhi.",
                "header",
                "Accept",
            )


def journal_query_error(loc: tuple, message: str) -> JSONResponse:
    """422 for a bad query parameter, with the pointer to the offending one.

    `loc` is the pydantic location, e.g. `("filter[q]",)` or
    `("page[size]",)`; the alias already carries the JSON:API spelling, so
    the pointer is just the alias with `/` in place of the brackets.
    """
    alias = str(loc[0])
    pointer = "/" + alias.replace("[", "/").replace("]", "")
    return error_response(
        422,
        "invalid_query_parameter",
        "Unprocessable Entity",
        message,
        {"pointer": pointer},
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


def journal_id(metadata: dict) -> str:
    """Resolve a resource id from the metadata, in the contract's order."""
    oai = metadata_text(metadata, "oai_identifier")
    match = _OAI_EPRINTS.fullmatch(oai) if oai else None
    if match:
        return match.group(1)
    if oai:
        return oai
    url = metadata_text(metadata, "url")
    if url:
        segments = [segment for segment in urlparse(url).path.split("/") if segment]
        if segments:
            return posixpath.splitext(segments[-1])[0]
    raise ValueError("missing_identity")


def journal_links(base: str, params: JournalParams, total: int) -> dict:
    """Build the collection links from the capped total."""

    def link(number: int) -> str:
        return (
            f"{base}?filter[q]={params.q}"
            f"&filter[threshold]={params.threshold}"
            f"&page[size]={params.size}"
            f"&page[number]={number}"
        )

    last = max(1, -(-total // params.size))  # ceil(total / size)
    return {
        "self": link(params.number),
        "first": link(1),
        "last": link(last),
        "prev": link(params.number - 1) if params.number > 1 else None,
        "next": link(params.number + 1) if params.number < last else None,
    }
