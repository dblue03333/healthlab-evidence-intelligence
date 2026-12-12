"""Offline acceptance for the source canary using the discovery adapters."""

import hashlib
import json
import logging
import stat
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import parse_qs, urlencode
from uuid import UUID

import httpx
import pytest

from healthlab.models import IngestionError
from healthlab.signal import __main__ as cli
from healthlab.signal import source_canary as canary

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests/fixtures/source_canary"
REGISTRY = ROOT / "config/signal_sources.json"
DATES = ["--mindate", "2026-12-04", "--maxdate", "2026-12-11"]
CATEGORIES = ("8358", "8351", "8360", "8356", "8355", "8338")
WHO_SEEDS = {
    "/vietnam/news/releases/1": "/vietnam/news/detail/",
    "/vietnam/news/feature-stories/1": "/vietnam/news/feature-stories/item/",
    "/vietnam/news/commentaries/1": "/vietnam/news/commentaries/detail/",
    "/vietnam/news/speeches/1": "/vietnam/news/speeches/speech/",
}
LISTING = "/tin-tuc-su-kien-c1780-p1.aspx"
TITLE = "SYNTHETIC ARTICLE TITLE SENTINEL"
ERROR = "SYNTHETIC PRIVATE EXCEPTION TEXT"
HCM_ARTICLE = "/canary-article-sentinel-c1780-101.aspx"
WHO_ARTICLE = "/news/item/10-12-2026-canary-article-sentinel"
PORTAL_ARTICLE = "https://moh.gov.vn/index.jsp?pageId=5803&aid=1&cid=8358"


def _html(content: str) -> httpx.Response:
    return httpx.Response(200, text=content, headers={"Content-Type": "text/html"})


def _card(path: str, css: str, day: str, title: str) -> str:
    return f'<div class="story"><span class="{css}">{day}</span><a href="{path}">{title}</a></div>'


@dataclass
class Site:
    top: int = 3
    office_change: bool = False
    unknown_parameter: str | None = None
    query_reordered: bool = False
    bad_category: bool = False
    empty_category: bool = False
    missing_scope: bool = False
    speeches: int = 1
    bad_speech_key: bool = False
    volume: int = 1
    search_total: int = 1
    date_conflict: bool = False
    requests: list[httpx.Request] = field(default_factory=list)
    steps: list[str] = field(default_factory=list)

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self.respond))

    def respond(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        key = (request.method, request.url.host, request.url.path)
        title = TITLE if self.volume == 1 else "A different synthetic headline"
        day = "09" if self.volume == 1 else "08"

        if key == ("POST", "moh.gov.vn", "/bridge"):
            assert request.url.params["url"] == "/portal/api/lay_bai_viet_theo_danh_muc"
            body = json.loads(request.content)
            category = body["MA_DANH_MUC"]
            assert category in CATEGORIES
            assert body == {
                "CHUYEN_TRANG": "BO_YTE",
                "NGON_NGU": "TIENG_VIET",
                "MA_DANH_MUC": category,
                "TYPE": 1,
                "PAGE_SIZE": 1000,
                "ISEXTEND": 1,
            }
            self.steps.append(f"moh:{category}")
            fixture = json.loads((FIXTURES / "moh_row.json").read_bytes())
            rows = [
                fixture
                | {
                    "MA": str(index),
                    "TIEU_DE": title,
                    "THOI_GIAN_XUAT_BAN": f"{day}/12/2026 08:30 AM",
                }
                for index in range(1, self.volume + 1)
            ]
            if category == "8358" and self.bad_category:
                rows[0]["RENAMED_TITLE"] = rows[0].pop("TIEU_DE")
            if category == "8358" and self.empty_category:
                rows = []
            return httpx.Response(
                200, json=[{"MA": category, "TOTAL_RECORD": len(rows), "ITEMS": rows}]
            )

        if key == ("GET", "medinet.hochiminhcity.gov.vn", LISTING):
            self.steps.append("hcm:listing")
            return _html(
                (FIXTURES / "hcm_listing.html")
                .read_text()
                .format(
                    scope="synthetic-missing" if self.missing_scope else "plcall_dtn_UpdatePanel1",
                    cards=_card(HCM_ARTICLE, "time", f"{day}/12/2026", title)
                    + "".join(
                        _card(f"/new-c1780-{index}.aspx", "time", f"{day}/12/2026", title)
                        for index in range(102, 101 + self.volume)
                    ),
                )
            )

        if (
            request.url.host == "medinet.hochiminhcity.gov.vn"
            and request.url.path == "/Search.aspx"
        ):
            assert request.url.params.multi_items() == [("key", "")]
            if request.method == "GET":
                self.steps.append("hcm:search")
                offset = 0
            else:
                assert request.method == "POST"
                self.steps.append("hcm:search:2")
                form = parse_qs(request.content.decode(), keep_blank_values=True)
                assert form["__EVENTTARGET"] == ["ctl00$plcall$Search1$grvmn"]
                assert form["__EVENTARGUMENT"] == ["Page$2"]
                assert form["__VIEWSTATE"] == [f"SYNTHETIC_VIEWSTATE_{self.volume}"]
                assert form["__EVENTVALIDATION"] == ["SYNTHETIC_EVENT_STATE"]
                assert request.headers.get("Cookie") == "synthetic=session"
                offset = 15
            response = _html(
                (FIXTURES / "hcm_search.html")
                .read_text()
                .format(
                    count=self.search_total,
                    cards="".join(
                        _card(
                            HCM_ARTICLE
                            if self.date_conflict and index == 0
                            else f"/canary-search-c1780-{401 + index}.aspx",
                            "time",
                            "07/12/2026" if self.date_conflict and index == 0 else f"{day}/12/2026",
                            title,
                        )
                        for index in range(offset, min(offset + 15, self.search_total))
                    ),
                    viewstate=f"SYNTHETIC_VIEWSTATE_{self.volume}",
                )
            )
            response.headers["set-cookie"] = "synthetic=session; Path=/"
            return response

        if key == ("GET", "www.who.int", "/health-topics/ageing"):
            self.steps.append("who:ageing")
            offices = sorted(canary_offices())
            if self.office_change:
                offices.append("deadbeef-0000-4000-8000-000000000001")
            query = canary.AGEING_QUERY | {
                "$top": str(self.top),
                "$filter": "publishingoffices/any(s:"
                + " or ".join(f"s eq {id_}" for id_ in offices)
                + ")",
            }
            if self.unknown_parameter is not None:
                query["synthetic_unknown"] = self.unknown_parameter
            pairs = list(query.items())
            if self.query_reordered:
                pairs.reverse()
            return _html(
                _card(WHO_ARTICLE, "timestamp", f"{day} December 2026", title)
                + f'<script>read: "/api/news/newsitems?{urlencode(pairs)}"</script>'
            )

        if (
            request.method == "GET"
            and request.url.host == "www.who.int"
            and request.url.path in WHO_SEEDS
        ):
            self.steps.append(request.url.path)
            return _html(
                "".join(
                    _card(
                        WHO_SEEDS[request.url.path] + f"synthetic-{index}",
                        "timestamp",
                        f"{day} December 2026",
                        title,
                    )
                    for index in range(self.volume)
                )
            )

        if key == ("GET", "www.who.int", "/api/news/speeches"):
            offset = int(request.url.params["$skip"])
            size = int(request.url.params["$top"])
            self.steps.append(f"who:speeches:{offset}")
            assert request.url.params["$count"] == "true"
            rows = [
                {
                    "Id": str(UUID(int=700 + index)),
                    "Provider": "dynamicProvider13",
                    "ItemDefaultUrl": f"/synthetic-speech-{index}",
                    "PublicationDateAndTime": f"2026-12-{day}T07:00:00Z",
                    "RenamedTitle" if self.bad_speech_key else "Title": title,
                }
                for index in range(offset, min(offset + size, self.speeches))
            ]
            return httpx.Response(200, json={"@odata.count": self.speeches, "value": rows})

        if key == ("GET", "www.who.int", "/api/news/newsitems"):
            self.steps.append("who:widget")
            assert int(request.url.params["$top"]) == self.top
            return httpx.Response(
                200,
                json={
                    "value": [
                        {
                            "ItemDefaultUrl": f"/{index:02d}-12-2026-canary-widget-{self.volume}",
                            "Title": title,
                            "FormatedDate": f"{index} December 2026",
                            "NewsType": "Synthetic",
                        }
                        for index in range(9, 9 - self.top, -1)
                    ]
                },
            )

        pytest.fail(
            f"Request outside synthetic discovery allowlist: {request.method} {request.url}"
        )


def canary_offices() -> set[str]:
    from healthlab.signal.who_inventory import AGEING_WIDGET_OFFICES

    return AGEING_WIDGET_OFFICES


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def block(_self, request):
        pytest.fail(f"Attempted a real HTTP request: {request.method} {request.url}")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", block)

    class FixtureFetcher(canary.HTMLFetcher):
        def __init__(self, client, store, policy, *, max_bytes):
            assert policy == canary.FetchPolicy()
            super().__init__(client, store, policy, max_bytes=max_bytes, sleep=lambda _: None)

    monkeypatch.setattr(canary, "HTMLFetcher", FixtureFetcher)


@pytest.fixture
def invoke(tmp_path, monkeypatch, capsys):
    def run(site, *, registry=REGISTRY, dates=DATES):
        monkeypatch.setattr(canary, "source_client", site.client)
        code = cli.main(
            [
                "source-canary",
                "--registry",
                str(registry),
                "--state",
                str(tmp_path / "state.json"),
                *dates,
            ]
        )
        output = capsys.readouterr()
        assert len(output.out.splitlines()) == 1
        return code, json.loads(output.out), output

    return run


def source(result, source_id):
    return next(entry for entry in result["sources"] if entry["source_id"] == source_id)


def state(tmp_path):
    return json.loads((tmp_path / "state.json").read_bytes())


def test_first_and_repeated_clean_run(invoke, tmp_path):
    for expected in (None, False):
        code, result, _ = invoke(Site())
        assert code == 0
        assert result["canary_version"] == "source-canary-1"
        assert result["status"] == "ok"
        assert result["fingerprint_changed"] is False
        assert [s["source_id"] for s in result["sources"]] == [
            "moh_portal",
            "hcm_health",
            "who_ageing",
        ]
        for s in result["sources"]:
            assert s["status"] == "ok"
            assert s["gap_codes"] == []
            fingerprint = s["fingerprint"]
            assert fingerprint["changed"] is expected
            assert fingerprint["baseline_sha256"] == (
                None if expected is None else fingerprint["sha256"]
            )
        assert source(result, "moh_portal")["counts"] == {
            "candidates": 1,
            "in_window_candidates": 1,
            "discovered_links": 1,
            "listing_pages": 6,
            "failed_pages": 0,
        }
    assert stat.S_IMODE((tmp_path / "state.json").stat().st_mode) == 0o600


def test_unsupported_disabled_and_vietnam_date_default(invoke, tmp_path, monkeypatch):
    class Clock:
        @staticmethod
        def now(tz):
            return datetime.fromisoformat("2026-12-10T18:10:00+00:00").astimezone(tz)

    monkeypatch.setattr(canary, "datetime", Clock)
    registry = json.loads(REGISTRY.read_bytes())
    registry["sources"] = [
        registry["sources"][0] | {"enabled": False},
        {
            "source_id": "manual_source",
            "organization": "Synthetic",
            "kind": "manual",
            "geography": "Vietnam",
            "usage_policy": "Synthetic offline test",
        },
    ]
    path = tmp_path / "registry.json"
    path.write_text(json.dumps(registry))
    site = Site()
    code, result, _ = invoke(site, registry=path, dates=[])
    assert code == 1
    assert result["status"] == "gap"
    assert result["error_code"] == "canary_no_sources_checked"
    assert result["window"] == {"mindate": "2026-12-04", "maxdate": "2026-12-11"}
    assert len(result["sources"]) == 1
    skipped = source(result, "manual_source")
    assert skipped["status"] == "skipped"
    assert skipped["gap_codes"] == ["canary_kind_unsupported"]
    assert skipped["fingerprint"] == {
        "sha256": None,
        "baseline_sha256": None,
        "changed": None,
        "changed_parts": [],
    }
    assert site.requests == []


def test_widget_fifth_office_gaps_and_keeps_baseline(invoke, tmp_path):
    assert invoke(Site())[0] == 0
    baseline = state(tmp_path)["baselines"]["who_ageing"]
    for _ in range(2):
        site = Site(office_change=True)
        code, result, _ = invoke(site)
        who = source(result, "who_ageing")
        assert code == 1 and result["status"] == "gap"
        assert result["fingerprint_changed"] is True
        assert who["status"] == "gap"
        assert who["gap_codes"] == ["who_ageing_widget_invalid"]
        assert who["fingerprint"]["changed"] is True
        assert "who_ageing.widget_declaration" in who["fingerprint"]["changed_parts"]
        assert who["fingerprint"]["baseline_sha256"] == baseline["sha256"]
        assert state(tmp_path)["baselines"]["who_ageing"] == baseline
        assert "who:widget" not in site.steps


def test_widget_accepted_drift_advances_and_reordering_is_stable(invoke, tmp_path):
    assert invoke(Site())[0] == 0
    code, result, _ = invoke(Site(top=2))
    who = source(result, "who_ageing")
    assert code == 3 and result["status"] == who["status"] == "ok"
    assert who["fingerprint"]["changed"] is True
    assert who["fingerprint"]["changed_parts"] == ["who_ageing.widget_declaration"]
    assert state(tmp_path)["baselines"]["who_ageing"]["sha256"] == who["fingerprint"]["sha256"]
    code, reordered, _ = invoke(Site(top=2, query_reordered=True))
    assert code == 0
    assert source(reordered, "who_ageing")["fingerprint"]["sha256"] == who["fingerprint"]["sha256"]


def test_listing_and_search_date_conflict_is_a_gap(invoke, tmp_path):
    assert invoke(Site())[0] == 0
    baseline = state(tmp_path)["baselines"]["hcm_health"]
    code, result, _ = invoke(Site(date_conflict=True))
    hcm = source(result, "hcm_health")
    assert code == 1
    assert result["status"] == "gap"
    assert hcm["status"] == "gap"
    assert "html_date_conflict" in hcm["gap_codes"]
    assert state(tmp_path)["baselines"]["hcm_health"] == baseline


def test_moh_renamed_field_leaves_gap_and_changed_fact(invoke):
    assert invoke(Site())[0] == 0
    code, result, output = invoke(Site(bad_category=True))
    moh = source(result, "moh_portal")
    assert code == 1 and moh["status"] == "gap"
    assert moh["gap_codes"] == ["portal_listing_invalid"]
    assert moh["fingerprint"]["changed_parts"] == ["moh_portal.category.8358.item_row_keys"]
    assert moh["counts"]["failed_pages"] == 1
    assert "source_id=moh_portal code=portal_listing_invalid" in output.err


def test_hcm_missing_scope_keeps_collection_gap(invoke):
    assert invoke(Site())[0] == 0
    code, result, _ = invoke(Site(missing_scope=True))
    hcm = source(result, "hcm_health")
    assert code == 1 and hcm["status"] == "gap"
    assert hcm["gap_codes"] == ["listing_chronological_scope_changed"]
    assert hcm["fingerprint"]["changed_parts"] == ["hcm_health.seed_1.chronological_scope"]


def test_weekly_content_and_page_count_changes_leave_fingerprints_stable(invoke, tmp_path):
    first, before, _ = invoke(Site())
    site = Site(volume=2, search_total=16, speeches=101)
    code, after, _ = invoke(site)
    assert first == code == 0
    for old, new in zip(before["sources"], after["sources"], strict=True):
        assert old["counts"]["candidates"] < new["counts"]["candidates"]
        assert old["fingerprint"]["sha256"] == new["fingerprint"]["sha256"]
        assert new["fingerprint"]["changed_parts"] == []
    assert "who:speeches:100" in site.steps
    assert "hcm:search:2" in site.steps
    facts = state(tmp_path)["baselines"]["hcm_health"]["facts"]
    assert facts["hcm_health.seed_1.listing_date"] == "1+"
    assert facts["hcm_health.seed_1.pagination_selector"] == "1"
    assert facts["hcm_health.seed_1.chronological_scope"] == "1"
    assert "SYNTHETIC_VIEWSTATE" not in (tmp_path / "state.json").read_text()


def test_zero_rows_carry_forward_speech_and_moh_facts(invoke, tmp_path):
    first, reference, _ = invoke(Site())
    path = "who_ageing.speeches_json.row_key_paths"
    row_keys = state(tmp_path)["baselines"]["who_ageing"]["facts"][path]
    assert first == 0 and ["Title"] in row_keys
    for site in (Site(speeches=0, empty_category=True), Site()):
        code, report, _ = invoke(site)
        assert code == 0
        for current in ("who_ageing", "moh_portal"):
            row = source(report, current)
            assert (
                row["fingerprint"]["sha256"] == source(reference, current)["fingerprint"]["sha256"]
            )
            assert row["fingerprint"]["changed"] is False
        assert state(tmp_path)["baselines"]["who_ageing"]["facts"][path] == row_keys
    code, report, _ = invoke(Site(bad_speech_key=True))
    who = source(report, "who_ageing")
    assert code == 1
    assert who["gap_codes"] == ["who_api_inventory_invalid"]
    assert who["fingerprint"]["changed_parts"] == [path]


def test_initial_empty_rows_do_not_make_first_schema_an_alert(invoke, tmp_path):
    assert invoke(Site(speeches=0, empty_category=True))[0] == 0
    path = "who_ageing.speeches_json.row_key_paths"
    assert state(tmp_path)["baselines"]["who_ageing"]["facts"][path] == "no_rows"
    code, result, _ = invoke(Site())
    assert code == 0
    assert source(result, "who_ageing")["fingerprint"]["changed"] is False
    assert ["Title"] in state(tmp_path)["baselines"]["who_ageing"]["facts"][path]


def test_unknown_query_values_are_hashed_and_distinct():
    def observation(token):
        query = urlencode({"$top": "3", "synthetic_unknown": token})
        return canary._declarations(f'read: "/api/news/newsitems?{query}"'.encode())

    first = "SYNTHETIC_PRIVATE_TOKEN_ONE"
    second = "SYNTHETIC_PRIVATE_TOKEN_TWO"
    expected = "sha256:" + hashlib.sha256(first.encode()).hexdigest()[:16]
    facts = observation(first)
    assert facts["widget_declaration"] == [
        {"path": "/api/news/newsitems", "query": [["$top", "3"], ["synthetic_unknown", expected]]}
    ]
    assert first not in json.dumps(facts)
    assert facts != observation(second)


def test_cli_requests_discovery_only_and_cleans_temp_store(invoke, tmp_path, monkeypatch, caplog):
    monkeypatch.chdir(tmp_path)
    roots = []

    def track_root(**kwargs):
        folder = TemporaryDirectory(dir=tmp_path, **kwargs)
        roots.append(Path(folder.name))
        return folder

    monkeypatch.setattr(canary, "TemporaryDirectory", track_root)
    monkeypatch.setattr(cli, "load_dotenv", lambda: pytest.fail("Canary loaded dotenv"))
    caplog.set_level(logging.DEBUG)
    site = Site()
    before = set(tmp_path.rglob("*"))
    code, result, output = invoke(site)
    assert code == 0
    assert site.steps == [
        *(f"moh:{i}" for i in CATEGORIES),
        "hcm:listing",
        "hcm:search",
        "who:ageing",
        *WHO_SEEDS,
        "who:speeches:0",
        "who:widget",
    ]
    assert all(s["counts"]["candidates"] for s in result["sources"])
    urls = {str(r.url) for r in site.requests}
    assert not any(
        forbidden in url
        for url in urls
        for forbidden in (HCM_ARTICLE, WHO_ARTICLE, PORTAL_ARTICLE, "layChiTietBaiViet")
    )
    assert all(not root.exists() for root in roots) and len(roots) == 1
    assert set(tmp_path.rglob("*")) - before == {tmp_path / "state.json"}
    for sentinel in (
        TITLE,
        HCM_ARTICLE,
        WHO_ARTICLE,
        "https://",
        "SYNTHETIC_VIEWSTATE",
        "CHUYEN_TRANG",
    ):
        assert sentinel not in output.out + output.err + caplog.text


def test_global_storage_config_refused_before_io(tmp_path, monkeypatch, capsys):
    def forbidden(*args, **kwargs):
        pytest.fail("Refusal must precede reading configuration or opening IO")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(Path, "read_bytes", forbidden)
    monkeypatch.setattr(canary, "source_client", forbidden)
    monkeypatch.setattr(cli, "RunStore", forbidden)
    assert cli.main(["--storage-config", "private-config-sentinel", "source-canary"]) == 1
    output = capsys.readouterr()
    assert json.loads(output.out)["error_code"] == "canary_storage_config_refused"
    assert "private-config-sentinel" not in output.out + output.err
    assert list(tmp_path.iterdir()) == []


def test_source_exceptions_are_safe_and_do_not_stop_other_sources(invoke, monkeypatch, caplog):
    adapter_for = canary.source_adapter_for

    def adapter(source):
        if source.source_id == "moh_portal":
            raise IngestionError("synthetic_ingestion_error", ERROR)
        if source.source_id == "hcm_health":
            raise RuntimeError(ERROR + " https://private.invalid")
        return adapter_for(source)

    monkeypatch.setattr(canary, "source_adapter_for", adapter)
    code, result, output = invoke(Site())
    assert code == 1 and result["status"] == "gap"
    assert source(result, "moh_portal")["gap_codes"] == ["synthetic_ingestion_error"]
    hcm = source(result, "hcm_health")
    assert hcm["gap_codes"] == ["canary_discovery_error"]
    assert hcm["error_type"] == "RuntimeError"
    assert source(result, "who_ageing")["status"] == "ok"
    assert ERROR not in output.out + output.err + caplog.text
    assert "https://private.invalid" not in output.out + output.err + caplog.text


def test_history_bound_and_atomic_write_failure(invoke, tmp_path, monkeypatch):
    import os

    for _ in range(9):
        assert invoke(Site())[0] == 0
    saved = state(tmp_path)
    assert len(saved["last_runs"]) == 8
    assert set(saved["last_runs"][0]["who_ageing"]) == {"gap_codes", "sha256"}
    state_path = tmp_path / "state.json"
    before = state_path.read_bytes()
    actual_replace = os.replace

    def fail_state_replace(src, dst):
        if dst == state_path:
            raise OSError(ERROR)
        actual_replace(src, dst)

    monkeypatch.setattr(os, "replace", fail_state_replace)
    code, result, output = invoke(Site(top=2))
    assert code == 1 and result["error_code"] == "canary_configuration_or_io"
    assert ERROR not in output.out + output.err
    assert state_path.read_bytes() == before
    assert set(tmp_path.iterdir()) == {state_path}


def test_invalid_state_is_not_replaced_or_used_for_discovery(invoke, tmp_path):
    path = tmp_path / "state.json"
    path.write_text("{}")
    path.chmod(0o600)
    site = Site()
    code, result, _ = invoke(site)
    assert code == 1 and result["error_code"] == "canary_configuration_or_io"
    assert site.requests == []
    assert path.read_text() == "{}"
