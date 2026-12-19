"""Link and identity tests for `service.jsonapi.resources`."""

from urllib.parse import unquote

import pytest

from service.jsonapi.resources import journal_id
from tests.support.service_fakes import _no_history, make_client

__all__ = ["_no_history"]

def _resource_segment(self_link):
    """The single path segment after the collection prefix of a self link."""
    marker = "/api/v1/journals/"
    assert marker in self_link, self_link
    return self_link.split(marker, 1)[1]


def _journals_fixture_metadatas():
    return [
        {"title": f"Judul {i}", "oai_identifier": f"oai:eprints2.undip.ac.id:{i}"}
        for i in range(5)
    ]


def test_journals_collection_self_link_addresses_the_route():
    client = make_client([0.01 * i for i in range(5)], metadatas=_journals_fixture_metadatas())
    params = {"filter[q]": "x", "page[size]": 2}
    first = client.get("/api/v1/journals", params=params).json()

    links = first["links"]
    # The collection self link addresses the route, never the resource route.
    assert "/api/v1/journals/journals/" not in links["self"]
    assert links["self"].endswith("/api/v1/journals") or (
        "/api/v1/journals?" in links["self"]
    )
    assert "filter[q]" in links["self"]


def test_journals_collection_links_carry_first_last_prev_next_and_boundary_nulls():
    client = make_client([0.01 * i for i in range(5)], metadatas=_journals_fixture_metadatas())
    params = {"filter[q]": "x", "page[size]": 2}
    first = client.get("/api/v1/journals", params=params).json()
    last = client.get(
        "/api/v1/journals", params={**params, "page[number]": 3}
    ).json()

    links = first["links"]
    for key in ("first", "last", "prev", "next"):
        assert key in links
    assert links["prev"] is None
    assert links["next"] is not None
    assert last["links"]["next"] is None
    assert last["links"]["prev"] is not None


def test_journals_resource_self_links_carry_percent_encoded_id():
    client = make_client([0.01 * i for i in range(5)], metadatas=_journals_fixture_metadatas())
    params = {"filter[q]": "x", "page[size]": 2}
    first = client.get("/api/v1/journals", params=params).json()
    last = client.get(
        "/api/v1/journals", params={**params, "page[number]": 3}
    ).json()

    for page in (first, last):
        for resource in page["data"]:
            self_link = resource["links"]["self"]
            assert "journals/journals" not in self_link
            segment = _resource_segment(self_link)
            # The id is percent-encoded, so a URL id never splits the path.
            assert "/" not in segment
            assert unquote(segment) == resource["id"]


def test_journals_url_identity_is_raw_in_id_and_percent_encoded_in_self_link():
    # A URL identity (the identity chain's last resort) is the url's last path
    # segment with its extension stripped, so it stays raw in `id` and is
    # percent-encoded in the self link, keeping the resource addressable.
    url_metadata = [{"title": "Url", "url": "http://x/0.pdf"}]
    url_body = make_client([0.1], metadatas=url_metadata).get(
        "/api/v1/journals", params={"filter[q]": "x"}
    ).json()
    url_resource = url_body["data"][0]
    url_segment = _resource_segment(url_resource["links"]["self"])
    assert url_resource["id"] == "0"
    assert "/" not in url_segment
    assert unquote(url_segment) == "0"


def test_journals_url_identity_uses_last_segment():
    metadatas = [
        {"title": "Trailing", "url": "https://eprints2.undip.ac.id/id/eprint/12345/"},
        {"title": "Pdf", "url": "http://what.ever.it.is/file.pdf"},
        {"title": "Deep", "url": "https://example.org/a/b/c"},
    ]
    body = make_client([0.1, 0.2, 0.3], metadatas=metadatas).get(
        "/api/v1/journals", params={"filter[q]": "x"}
    ).json()
    assert [resource["id"] for resource in body["data"]] == ["12345", "file", "c"]


def test_journals_url_identity_distinct_last_segments_are_distinct_ids():
    metadatas = [
        {"title": "One", "url": "https://example.org/a/first"},
        {"title": "Two", "url": "https://example.org/a/second"},
    ]
    body = make_client([0.1, 0.2], metadatas=metadatas).get(
        "/api/v1/journals", params={"filter[q]": "x"}
    ).json()
    ids = [resource["id"] for resource in body["data"]]
    assert ids == ["first", "second"]
    assert len(set(ids)) == 2


@pytest.mark.parametrize(
    "metadata, expected",
    [
        ({"oai_identifier": "oai:eprints2.undip.ac.id:12345"}, "12345"),
        ({"oai_identifier": "other-id"}, "other-id"),
        ({"url": "https://eprints2.undip.ac.id/id/eprint/9/"}, "9"),
        ({"url": "http://what.ever.it.is/file.pdf"}, "file"),
    ],
)
def test_journal_id_resolves_each_branch(metadata, expected):
    assert journal_id(metadata) == expected


def test_journal_id_without_identity_raises():
    with pytest.raises(ValueError):
        journal_id({"title": "only title"})
