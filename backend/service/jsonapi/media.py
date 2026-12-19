"""JSON:API 1.1 media-type negotiation for the journals collection."""

from fastapi import Request
from fastapi.responses import JSONResponse

from service.jsonapi.errors import JSONAPI_MEDIA_TYPE, error_response

_ALLOWED_CONTENT_TYPE_PARAMS = {"ext", "profile"}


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
