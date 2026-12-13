from unittest.mock import MagicMock

import pytest

from hda.stac import Page, StacMixin, validate_interval


@pytest.mark.parametrize(
    ("interval", "valid"),
    [
        (None, True),
        ("2020-01-01Z", True),
        ("2020-01-01T00:00:00Z", True),
        ("2020-01-01Z/2020-02-01T12:00:00Z", True),
        ("2020-01-01", False),
        ("2020-01-01Z/", False),
        ("yesterday", False),
    ],
)
def test_validate_interval(interval, valid):
    assert validate_interval(interval) is valid


def _links(page, has_next):
    links = [{"rel": "self", "href": f"https://hda.test/stac/collections/?page={page}"}]
    if has_next:
        links.append({"rel": "next", "href": f"https://hda.test/stac/collections/?page={page + 1}"})
    return links


class TestPage:
    def test_properties(self):
        response = {
            "collections": [{"id": "a"}, {"id": "b"}],
            "numberMatched": 45,
            "numberReturned": 2,
            "links": _links(2, has_next=True),
        }
        page = Page(response, MagicMock(), "collections")

        assert page.items == [{"id": "a"}, {"id": "b"}]
        assert page.current_page == 2
        assert page.total_pages == 3
        assert page.has_next is True
        assert str(page) == "Page 2 of 3, 2 items"
        assert repr(page) == "<Page(page=2, total=3)>"

    def test_defaults(self):
        page = Page({}, MagicMock(), "items")
        assert page.items == []
        assert page.current_page == 1
        assert page.total_pages == 0
        assert page.has_next is False

    def test_custom_limit(self):
        page = Page({"numberMatched": 45}, MagicMock(), "items", limit=10)
        assert page.total_pages == 5

    def test_next_page(self):
        client = MagicMock()
        client.get.return_value = {"collections": [{"id": "c"}], "links": _links(3, has_next=False)}
        page = Page({"links": _links(2, has_next=True)}, client, "collections")

        nxt = page.next_page()

        client.get.assert_called_once_with("https://hda.test/stac/collections/?page=3")
        assert nxt.items == [{"id": "c"}]
        assert nxt.current_page == 3
        assert nxt.has_next is False


class TestStacMixin:
    @pytest.fixture
    def http(self):
        return MagicMock()

    @pytest.fixture
    def stac(self, http):
        return StacMixin(http)

    def test_get_info(self, stac, http):
        assert stac.get_info() is http.get.return_value
        http.get.assert_called_once_with("stac/")

    def test_get_conformance(self, stac, http):
        stac.get_conformance()
        http.get.assert_called_once_with("stac/conformance/")

    def test_get_collections_page(self, stac, http):
        http.get.return_value = {"collections": [{"id": "x"}]}
        page = stac.get_collections_page(page=2)
        http.get.assert_called_once_with("stac/collections/?page=2")
        assert page.items == [{"id": "x"}]

    def test_get_collection_quotes_id(self, stac, http):
        stac.get_collection("EO:ESA:DAT:SENTINEL-1")
        http.get.assert_called_once_with("stac/collections/EO%3AESA%3ADAT%3ASENTINEL-1")

    def test_get_items_page(self, stac, http):
        http.get.return_value = {"items": [], "numberMatched": 50}
        page = stac.get_items_page("C 1", limit=10, page=3)
        http.get.assert_called_once_with("stac/collections/C%201/items?page=3&limit=10")
        assert page.total_pages == 5

    def test_get_item(self, stac, http):
        stac.get_item("C", "I/1")
        http.get.assert_called_once_with("stac/collections/C/items/I/1")

    def test_search_builds_payload(self, stac, http):
        stac.search(
            collections=["C"],
            bbox=(0, 0, 1, 1),
            interval="2020-01-01Z/2020-02-01Z",
            limit=5,
            query={"eo:cloud_cover": {"lt": 10}},
        )
        http.post.assert_called_once_with(
            {
                "collections": ["C"],
                "bbox": (0, 0, 1, 1),
                "datetime": "2020-01-01Z/2020-02-01Z",
                "limit": 5,
                "query": {"eo:cloud_cover": {"lt": 10}},
            },
            "stac/search",
        )

    def test_search_rejects_bad_interval(self, stac, http):
        with pytest.raises(ValueError, match="Bad interval format"):
            stac.search(interval="last week")
        http.post.assert_not_called()
