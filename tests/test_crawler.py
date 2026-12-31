from __future__ import annotations

import logging
import warnings

import httpx
import pytest
import respx
from bs4 import XMLParsedAsHTMLWarning

from job_explorer.crawler import (
    RequestFailed,
    crawl_all,
    crawl_source,
    extract_description,
    extract_items,
    send_request,
    title_matches_any,
)
from job_explorer.models import DetailSpec, HttpRequest, ItemsSpec, Source
from tests.conftest import nosleep

SEARCH_JSON = {"results": [{"id": "123", "title": "Backend", "html_url": "https://example.com/jobs/123"}]}
DETAIL_JSON = {"description": "Need Python"}
JSON_BODY = """
{
  "results": [
    {"id": "123", "title": "Backend", "html_url": "/jobs/123"},
    {"id": "456", "title": "Frontend", "html_url": "https://example.com/jobs/456"}
  ]
}
"""
HTML_BODY = """
<html><body>
  <article class="job"><a class="title" href="/jobs/1" data-id="1">One</a></article>
  <article class="job"><a class="title" href="/jobs/2" data-id="2">Two</a></article>
</body></html>
"""


def _source(**kwargs) -> Source:
    data = dict(
        id="example",
        search_request=HttpRequest(
            method="GET",
            url="https://example.com/search",
            headers={"Accept": "application/json"},
        ),
        items=ItemsSpec(
            kind="json",
            list="$.results",
            fields={"id": "id", "title": "title", "url": "html_url"},
        ),
        detail_request=DetailSpec(
            request=HttpRequest(method="GET", url="https://example.com/jobs/{id}"),
            description="$.description",
        ),
    )
    data.update(kwargs)
    return Source(**data)


@respx.mock
async def test_search_then_detail_url_and_user_agent() -> None:
    search = respx.get("https://example.com/search").mock(
        return_value=httpx.Response(200, json=SEARCH_JSON)
    )
    detail = respx.get("https://example.com/jobs/123").mock(
        return_value=httpx.Response(200, json=DETAIL_JSON)
    )
    async with httpx.AsyncClient(headers={"User-Agent": "Ada Lovelace (ada@example.com)"}) as client:
        items = await crawl_source(client, _source(), sleep=nosleep)
    assert items[0].description == "Need Python"
    assert items[0].skipped_detail is False
    assert search.called
    assert detail.called
    assert search.calls[0].request.headers["user-agent"] == "Ada Lovelace (ada@example.com)"
    assert detail.calls[0].request.headers["user-agent"] == "Ada Lovelace (ada@example.com)"


@respx.mock
async def test_skip_detail_ids_makes_no_detail_call() -> None:
    respx.get("https://example.com/search").mock(return_value=httpx.Response(200, json=SEARCH_JSON))
    detail = respx.get("https://example.com/jobs/123").mock(
        return_value=httpx.Response(200, json=DETAIL_JSON)
    )
    async with httpx.AsyncClient() as client:
        items = await crawl_source(
            client,
            _source(),
            skip_detail_ids={"example:123"},
            sleep=nosleep,
        )
    assert detail.call_count == 0
    assert items[0].skipped_detail is True
    assert items[0].description is None


@respx.mock
async def test_retry_on_5xx() -> None:
    sleeps: list[float] = []

    async def record(delay: float) -> None:
        sleeps.append(delay)

    route = respx.get("https://example.com/search").mock(
        side_effect=[
            httpx.Response(500, text="nope"),
            httpx.Response(200, json=SEARCH_JSON),
        ]
    )
    request = HttpRequest(method="GET", url="https://example.com/search")
    async with httpx.AsyncClient() as client:
        response = await send_request(client, request, sleep=record)
    assert response.status_code == 200
    assert route.call_count == 2
    assert sleeps == [0.5]


@respx.mock
async def test_request_delay_paces_every_source_including_retries() -> None:
    sleeps: list[float] = []

    async def record(delay: float) -> None:
        sleeps.append(delay)

    respx.get("https://a.example/search").mock(
        side_effect=[
            httpx.Response(429, text="slow"),
            httpx.Response(
                200,
                json={"results": [{"id": "1", "title": "Backend", "html_url": "/jobs/1"}]},
            ),
        ]
    )
    respx.get("https://a.example/jobs/1").mock(
        return_value=httpx.Response(200, json={"description": "Need Python"})
    )
    respx.get("https://b.example/search").mock(
        return_value=httpx.Response(
            200,
            json={"results": [{"id": "2", "title": "Backend", "html_url": "/jobs/2"}]},
        )
    )
    respx.get("https://b.example/jobs/2").mock(
        return_value=httpx.Response(200, json={"description": "Need Python"})
    )
    sources = [
        _source(
            id="a",
            search_request=HttpRequest(method="GET", url="https://a.example/search"),
            detail_request=DetailSpec(
                request=HttpRequest(method="GET", url="https://a.example/jobs/{id}"),
                description="$.description",
            ),
        ),
        _source(
            id="b",
            search_request=HttpRequest(method="GET", url="https://b.example/search"),
            detail_request=DetailSpec(
                request=HttpRequest(method="GET", url="https://b.example/jobs/{id}"),
                description="$.description",
            ),
        ),
    ]
    async with httpx.AsyncClient() as client:
        items = await crawl_all(client, sources, sleep=record, request_delay_seconds=2)
    assert [item.id for item in items] == ["a:1", "b:2"]
    assert sleeps == [8.0, 2.0, 2.0, 2.0, 2.0]


@respx.mock
async def test_retry_gives_up_with_http_error() -> None:
    respx.get("https://example.com/search").mock(return_value=httpx.Response(503, text="down"))
    request = HttpRequest(method="GET", url="https://example.com/search")
    async with httpx.AsyncClient() as client:
        with pytest.raises(RequestFailed, match="GET https://example.com/search failed: HTTP 503"):
            await send_request(client, request, sleep=nosleep)


@respx.mock
async def test_disconnect_is_request_failed() -> None:
    respx.get("https://example.com/search").mock(
        side_effect=httpx.RemoteProtocolError("Server disconnected without sending a response.")
    )
    request = HttpRequest(method="GET", url="https://example.com/search")
    async with httpx.AsyncClient() as client:
        with pytest.raises(RequestFailed, match="GET https://example.com/search failed"):
            await send_request(client, request, sleep=nosleep)


@respx.mock
async def test_one_failed_request_skips_source_and_continues() -> None:
    first = respx.get("https://a.example/search").mock(return_value=httpx.Response(503, text="down"))
    second = respx.get("https://b.example/search").mock(
        return_value=httpx.Response(
            200,
            json={"results": [{"id": "ok", "title": "Kept", "html_url": "https://b.example/ok"}]},
        )
    )
    respx.get("https://example.com/jobs/ok").mock(return_value=httpx.Response(200, json=DETAIL_JSON))
    sources = [
        _source(
            id="first",
            search_request=HttpRequest(method="GET", url="https://a.example/search"),
        ),
        _source(
            id="second",
            search_request=HttpRequest(method="GET", url="https://b.example/search"),
        ),
    ]
    async with httpx.AsyncClient() as client:
        items = await crawl_all(client, sources, sleep=nosleep)
    assert first.call_count == 3
    assert second.call_count == 1
    assert [item.id for item in items] == ["second:ok"]
    assert items[0].description == "Need Python"


@respx.mock
async def test_one_failed_detail_continues_remaining_details() -> None:
    respx.get("https://example.com/search").mock(
        return_value=httpx.Response(
            200,
            json={
                "results": [
                    {"id": "1", "title": "A", "html_url": "/1"},
                    {"id": "2", "title": "B", "html_url": "/2"},
                ]
            },
        )
    )
    first = respx.get("https://example.com/jobs/1").mock(
        side_effect=httpx.RemoteProtocolError("Server disconnected without sending a response.")
    )
    second = respx.get("https://example.com/jobs/2").mock(
        return_value=httpx.Response(200, json=DETAIL_JSON)
    )
    async with httpx.AsyncClient() as client:
        items = await crawl_source(client, _source(), sleep=nosleep)
    assert first.call_count == 1
    assert second.call_count == 1
    assert items[0].id == "example:1"
    assert items[0].description == ""
    assert items[1].id == "example:2"
    assert items[1].description == "Need Python"


@respx.mock
async def test_detail_cap() -> None:
    respx.get("https://example.com/search").mock(
        return_value=httpx.Response(
            200,
            json={
                "results": [
                    {"id": "1", "title": "A", "html_url": "/1"},
                    {"id": "2", "title": "B", "html_url": "/2"},
                ]
            },
        )
    )
    respx.get("https://example.com/jobs/1").mock(return_value=httpx.Response(200, json=DETAIL_JSON))
    respx.get("https://example.com/jobs/2").mock(return_value=httpx.Response(200, json=DETAIL_JSON))
    async with httpx.AsyncClient() as client:
        items = await crawl_source(client, _source(max_detail_requests=1), sleep=nosleep)
    assert items[0].description == "Need Python"
    assert items[1].description == ""
    assert respx.calls.call_count == 2


@respx.mock
async def test_duplicate_search_id_is_warned(caplog) -> None:
    respx.get("https://example.com/search").mock(
        return_value=httpx.Response(
            200,
            json={
                "results": [
                    {"id": "123", "title": "Backend", "html_url": "https://example.com/jobs/123"},
                    {"id": "123", "title": "Dup", "html_url": "https://example.com/jobs/123"},
                ]
            },
        )
    )
    respx.get("https://example.com/jobs/123").mock(return_value=httpx.Response(200, json=DETAIL_JSON))
    async with httpx.AsyncClient() as client:
        items = await crawl_source(client, _source(), sleep=nosleep)
    assert len(items) == 1
    assert "duplicate position id example:123" in caplog.text


def test_title_matches_any_is_case_insensitive() -> None:
    needles = ["Engineer", "Developer"]
    assert title_matches_any("Senior Software ENGINEER", needles)
    assert title_matches_any("backend developer", needles)
    assert title_matches_any("Staff Engineer, Platform", needles)
    assert not title_matches_any("Product Manager", needles)
    assert not title_matches_any("", needles)
    assert title_matches_any("Product Manager", [])


@respx.mock
async def test_title_contains_any_skips_other_titles_and_their_details(
    caplog: pytest.LogCaptureFixture,
) -> None:
    respx.get("https://example.com/search").mock(
        return_value=httpx.Response(
            200,
            json={
                "results": [
                    {"id": "1", "title": "Senior Software ENGINEER", "html_url": "/1"},
                    {"id": "2", "title": "Product Manager", "html_url": "/2"},
                    {"id": "3", "title": "backend developer", "html_url": "/3"},
                ]
            },
        )
    )
    engineer = respx.get("https://example.com/jobs/1").mock(
        return_value=httpx.Response(200, json=DETAIL_JSON)
    )
    manager = respx.get("https://example.com/jobs/2").mock(
        return_value=httpx.Response(200, json=DETAIL_JSON)
    )
    developer = respx.get("https://example.com/jobs/3").mock(
        return_value=httpx.Response(200, json=DETAIL_JSON)
    )
    async with httpx.AsyncClient() as client:
        with caplog.at_level(logging.INFO, logger="job_explorer.crawler"):
            items = await crawl_source(
                client,
                _source(),
                sleep=nosleep,
                title_contains_any=["Engineer", "Developer"],
            )
    assert [item.title for item in items] == ["Senior Software ENGINEER", "backend developer"]
    assert engineer.called
    assert developer.called
    assert not manager.called
    assert "source example: skipped 1 positions; title did not contain any of ['Engineer', 'Developer']" in caplog.text
    assert "source example: skipped title: Product Manager" in caplog.text


def test_json_items_and_relative_urls() -> None:
    spec = ItemsSpec(
        kind="json",
        list="$.results",
        fields={"id": "id", "title": "title", "url": "html_url"},
    )
    items = extract_items(JSON_BODY, spec, base_url="https://example.com/search")
    assert [item["id"] for item in items] == ["123", "456"]
    assert items[0]["url"] == "https://example.com/jobs/123"
    assert items[1]["url"] == "https://example.com/jobs/456"


def test_url_template_builds_job_link() -> None:
    spec = ItemsSpec(
        kind="json",
        list="$.results",
        fields={"id": "id", "title": "title"},
        url_template="https://careers.example.com/job/{id}",
    )
    items = extract_items(JSON_BODY, spec)
    assert items[0]["url"] == "https://careers.example.com/job/123"


def test_json_skips_missing_id(caplog) -> None:
    body = '{"results": [{"title": "x"}, {"id": "ok", "title": "y"}]}'
    spec = ItemsSpec(kind="json", list="$.results", fields={"id": "id", "title": "title"})
    items = extract_items(body, spec, source_id="example")
    assert [item["id"] for item in items] == ["ok"]
    assert "skipping example item 0: missing id" in caplog.text


def test_jsonpath_filter_skips_objects_without_id(caplog) -> None:
    body = """
    [
      {"legal": "credit the source"},
      {"id": "113", "position": "Python"}
    ]
    """
    spec = ItemsSpec(
        kind="json",
        list="$[?(@.id)]",
        fields={"id": "id", "title": "position"},
    )
    items = extract_items(body, spec, source_id="remoteok")
    assert [item["id"] for item in items] == ["113"]
    assert "missing id" not in caplog.text


def test_html_items() -> None:
    spec = ItemsSpec(
        kind="html",
        list="article.job",
        fields={
            "id": "a.title@data-id",
            "title": "a.title",
            "url": "a.title@href",
        },
    )
    items = extract_items(HTML_BODY, spec, base_url="https://example.com/")
    assert items[0] == {"id": "1", "title": "One", "url": "https://example.com/jobs/1"}
    assert items[1]["id"] == "2"


def test_rss_items_use_xml_parser() -> None:
    rss = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <item>
      <title>Python role</title>
      <guid>https://example.com/jobs/99</guid>
      <description>Remote Python</description>
    </item>
  </channel>
</rss>
"""
    spec = ItemsSpec(
        kind="html",
        list="item",
        fields={"id": "guid", "title": "title", "description": "description"},
        url_template="{id}",
    )
    with warnings.catch_warnings():
        warnings.simplefilter("error", XMLParsedAsHTMLWarning)
        items = extract_items(
            rss, spec, content_type="application/rss+xml; charset=utf-8"
        )
    assert items[0]["id"] == "https://example.com/jobs/99"
    assert items[0]["title"] == "Python role"
    assert items[0]["url"] == "https://example.com/jobs/99"
    assert "Remote Python" in items[0]["description"]


def test_keep_if_drops_non_matching_location() -> None:
    body = """
    {"results": [
      {"id": "us", "title": "US role", "html_url": "/us", "location": "USA, Canada"},
      {"id": "eu", "title": "EU role", "html_url": "/eu", "location": "Europe only"}
    ]}
    """
    spec = ItemsSpec(
        kind="json",
        list="$.results",
        fields={"id": "id", "title": "title", "url": "html_url", "location": "location"},
        keep_if={"fields": ["location"], "contains_any": ["USA", "United States"]},
    )
    items = extract_items(body, spec, base_url="https://example.com/")
    assert [item["id"] for item in items] == ["us"]
    assert items[0]["url"] == "https://example.com/us"


def test_keep_if_list_requires_every_group() -> None:
    body = """
    {"results": [
      {"id": "keep", "title": "Python engineer", "html_url": "/keep", "location": "USA Remote"},
      {"id": "eu", "title": "Python engineer", "html_url": "/eu", "location": "Europe only"},
      {"id": "us-java", "title": "Java engineer", "html_url": "/java", "location": "USA Remote"}
    ]}
    """
    spec = ItemsSpec(
        kind="json",
        list="$.results",
        fields={"id": "id", "title": "title", "url": "html_url", "location": "location"},
        keep_if=[
            {"fields": ["title"], "contains_any": ["Python"]},
            {"fields": ["location"], "contains_any": ["USA", "United States"]},
        ],
    )
    items = extract_items(body, spec, base_url="https://example.com/")
    assert [item["id"] for item in items] == ["keep"]


def test_keep_if_fields_must_exist_in_items_fields() -> None:
    with pytest.raises(ValueError, match="keep_if.fields"):
        ItemsSpec(
            kind="json",
            list="$.results",
            fields={"id": "id", "title": "title"},
            keep_if={"fields": ["location"], "contains_any": ["USA"]},
        )


def test_description_field_from_detail_json() -> None:
    assert extract_description('{"description": "Build APIs"}', "$.description", kind="json") == "Build APIs"


def test_description_strips_html_in_json() -> None:
    body = '{"description": "<p style=\\"margin: 0\\">&nbsp;We have an opportunity</p>"}'
    assert extract_description(body, "$.description", kind="json") == "We have an opportunity"


def test_description_field_from_detail_html() -> None:
    html = "<html><div class='desc'>Hello <b>world</b></div></html>"
    assert "Hello" in extract_description(html, "div.desc", kind="html")


def test_jsonld_script_description_is_decoded() -> None:
    html = """
    <html><head>
    <script type="application/ld+json">
    {"@type":"JobPosting","description":"<p>WHO WE ARE LOOKING FOR</p><p>Build APIs in Python.</p>"}
    </script>
    </head></html>
    """
    text = extract_description(html, 'script[type="application/ld+json"]', kind="html")
    assert "WHO WE ARE LOOKING FOR" in text
    assert "Build APIs in Python." in text
    assert "<p>" not in text
