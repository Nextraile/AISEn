"""OAI page bytes: XML 1.0 repair and the response's cursor and identity."""

from __future__ import annotations

import re

# XML 1.0 permits #x9, #xA, #xD, [#x20-#xD7FF], [#xE000-#xFFFD] and
# [#x10000-#x10FFFF]; everything else must go before a parser sees it.
# eprints2 emits U+FFFE inside at least one abstract, which is what expat
# rejects, and the cursor is page-granular, so an unrepaired page wedges the
# harvest permanently.
_ILLEGAL_XML_CHARS = re.compile(
    "[^\u0009\u000A\u000D\u0020-\uD7FF\uE000-\uFFFD\U00010000-\U0010FFFF]"
)


def _strip_illegal_xml_chars(raw: bytes) -> tuple[bytes, list[int]]:
    """Drop characters XML 1.0 forbids; return the bytes and the code points removed.

    Ported from the raw dump tool (`_repair`), which is the measured reference:
    it decoded as UTF-8 and re-encoded the same way, and every repaired page it
    recorded parsed afterwards.
    """
    removed: list[int] = []

    def _drop(match) -> str:
        removed.append(ord(match.group(0)))
        return ""

    text = raw.decode("utf-8", "replace")
    return _ILLEGAL_XML_CHARS.sub(_drop, text).encode("utf-8"), removed


_OAI_NS = "{http://www.openarchives.org/OAI/2.0/}"


def _page_cursor(stream) -> str | None:
    """The resumption token that names the page currently being consumed.

    `stream.resumption_token` is NOT this value. sickle stores the token of the
    *next* response before it yields the first record of the current one, so
    committing it skips a page on resume. Measured against the live endpoint:
    it read `offset=215` while records 108..214 of the `offset=108` page were
    still being handed out, and a resumed run then lost 12 records.

    The response's own `<request resumptionToken="...">` element names the page
    being read, which is exactly what a resume must send back. The first page is
    requested without a token, so the attribute is absent and the cursor is
    None: a crash there restarts from the top, which is correct and cheap.
    """
    xml = getattr(getattr(stream, "oai_response", None), "xml", None)
    if xml is None:
        return None
    request = xml.find(f"{_OAI_NS}request")
    if request is None:
        return None
    return request.attrib.get("resumptionToken") or None


def _page_record_count(stream) -> int | None:
    """How many records the response currently being consumed contains.

    `None` for an injected iterable, which has no OAI response behind it. That
    is what tells `harvest()` whether a page boundary can be trusted at all.
    """
    xml = getattr(getattr(stream, "oai_response", None), "xml", None)
    if xml is None:
        return None
    return len(xml.findall(f".//{_OAI_NS}record"))


def _page_sha256(stream) -> str:
    """sha256 of the raw bytes of the page the stream is currently yielding.

    Empty for an injected iterable or the seed import, neither of which has an
    HTTP response behind the record.
    """
    client = getattr(stream, "sickle", None)
    return str(getattr(client, "last_page_sha256", "") or "")
