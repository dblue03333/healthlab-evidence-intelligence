"""Offline discovery regressions on immutable responses from the actual sources."""

import json
from datetime import date
from pathlib import Path

import httpx
import pytest

from healthlab.signal.contracts import Registry
from healthlab.signal.discovery import discover_listings
from healthlab.signal.source_http import FetchPolicy, HTMLFetcher
from healthlab.store import RunStore
from tests.test_signal_collector_regressions import captured


def test_hcm_page_one_seed_skips_redirecting_alias_and_follows_page_two(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[1]
    registry = Registry.model_validate_json((root / "config/signal_sources.json").read_bytes())
    source = next(s for s in registry.sources if s.source_id == "hcm_health")
    first, bare = captured("hcm_coverage_listing_20261027")
    second, page_two = captured("hcm_coverage_page2_20261027")
    page_one = "https://medinet.hochiminhcity.gov.vn/tin-tuc-su-kien-c1780-p1.aspx"
    search = "https://medinet.hochiminhcity.gov.vn/Search.aspx?key="
    search_html = (root / "tests/fixtures/source_canary/hcm_search.html").read_text()
    responses = {
        page_one: first,
        page_two: second,
        search: search_html.format(count=0, cards="", viewstate="SYNTHETIC_STATE").encode(),
    }
    requests = []

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        url = str(request.url)
        requests.append(url)
        if url == bare:
            return httpx.Response(302, headers={"Location": "/redirected-c1780-76234.aspx"})
        return httpx.Response(200, content=responses[url], headers={"Content-Type": "text/html"})

    store = RunStore(tmp_path)
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        fetcher = HTMLFetcher(client, store, FetchPolicy(max_attempts=1, request_interval=0))
        result = discover_listings(
            store,
            source,
            fetcher,
            {"responses": {}, "http_attempts": []},
            lambda: None,
            mindate=date(2026, 10, 7),
        )

    assert result["listing_gaps"] == []
    assert result["discovery_complete"] and result["pagination_followed"]
    assert requests == [page_one, page_two, search]
    first_page, second_page, _ = result["listing_pages"]
    assert bare in first_page["observed_pagination_urls"]
    assert first_page["pagination_urls"] == [page_two]
    assert second_page["stop_reason"] == "publication_boundary"
    first_urls, second_urls = (set(page["candidate_urls"]) for page in (first_page, second_page))
    assert first_urls and second_urls - first_urls
    assert {c["url"] for c in result["candidates"]} == first_urls | second_urls


@pytest.mark.parametrize(
    "name,source_id,count,expected_gap",
    [
        ("moh_discovery_home", "moh_population", 48, "javascript_pagination_unread"),
        ("moh_discovery_archive", "moh_population", 15, "listing_budget_exhausted"),
        ("hcm_discovery_page2", "hcm_health", 30, "listing_budget_exhausted"),
        ("who_discovery_vietnam", "who_ageing", 8, None),
    ],
)
def test_actual_listing_contracts(tmp_path, name, source_id, count, expected_gap):
    raw, url = captured(name)
    registry = Registry.model_validate_json(
        Path("tests/fixtures/signal_html/population_registry_legacy.json").read_bytes()
    )
    original = next(s for s in registry.sources if s.source_id == source_id)
    config = original.model_dump()
    config["url"] = url
    config["html_discovery"].update(additional_listing_urls=[], max_listing_pages=1)
    # These fixtures also preserve the older all-links HTML traversal contract.
    if source_id == "moh_population":
        config["html_discovery"].update(
            wordpress_api_url=None,
            listing_path_patterns=[r"/danh-muc-tin-tuc/[^/]+/(?:page/\d+/)?"],
        )
    if source_id == "hcm_health":
        config["html_discovery"].update(stop_before_window=False, sequential_page_pattern=None)
    source = type(original).model_validate(config)
    store = RunStore(tmp_path)
    digest = store.put(raw)

    class SavedResponse:
        def fetch(self, requested_url, checkpoint, save):
            assert requested_url == url
            return raw, digest

    result = discover_listings(
        store, source, SavedResponse(), {}, lambda: None, mindate=date(2026, 10, 12)
    )
    page = result["listing_pages"][0]
    assert page["candidate_count"] == count
    assert result["discovery_complete"] == (expected_gap is None)
    if expected_gap:
        assert expected_gap in {g["code"] for g in result["listing_gaps"]}
    if source_id == "who_ageing":
        assert page["publication_dates_known"] == count
        assert page["publication_range"] == {"min": "2026-05-28", "max": "2026-10-02"}
        assert page["stop_reason"] == "publication_boundary"
        for evidence in result["date_evidence"].values():
            assert all(e["listing_url"] == url and e["raw_sha256"] == digest for e in evidence)
    if source_id == "hcm_health":
        assert page["publication_dates_known"] == count
        assert all(
            u.startswith("https://medinet.hochiminhcity.gov.vn/") for u in page["pagination_urls"]
        )
        assert any("-p3.aspx" in u for u in page["pagination_urls"])
    assert json.loads(json.dumps(result["listing_pages"])) == result["listing_pages"]
