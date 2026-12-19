"""JSON:API 1.1 resource ids and page links for the journals collection."""

import posixpath
import re
from urllib.parse import urlparse

from service.jsonapi.params import JournalParams
from service.search.ranking import metadata_text

_OAI_EPRINTS = re.compile(r"oai:eprints2\.undip\.ac\.id:(\d+)")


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
