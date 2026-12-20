"""Bounded WHO Vietnam speeches and Ageing news widget supplements."""

import json
import re
from collections.abc import Callable
from datetime import datetime, timedelta
from urllib.parse import parse_qsl, urlencode, urlsplit
from uuid import UUID

from healthlab.common import JsonObject
from healthlab.models import IngestionError
from healthlab.signal.contracts import Source
from healthlab.signal.html_adapter import ConfiguredHTMLAdapter, parse_day
from healthlab.signal.html_tree import ArticleTree
from healthlab.signal.source_http import HTMLFetcher
from healthlab.signal.source_probe import MAX_LINKS

SITE = "bad9ef31-b8f9-4c48-b98f-345320b3367a"
PROVIDER = "dynamicProvider13"
ENDPOINT = "https://www.who.int/api/news/speeches"
PREFIX = "https://www.who.int/vietnam/news/speeches/speech"
VERSION = "who-vietnam-speeches-1"


def supplement_speeches(
    result: JsonObject,
    source: Source,
    fetcher: HTMLFetcher,
    checkpoint: JsonObject,
    save: Callable,
    *,
    mindate,
    maxdate,
) -> JsonObject:
    from healthlab.signal.discovery import FATAL_STORAGE

    if maxdate is None or maxdate < mindate:
        raise ValueError("WHO inventory requires a complete date window")
    rules = source.html_discovery
    if rules is None:  # Only sources configured for this discovery branch reach here.
        raise ValueError("Source has no HTML discovery rules")
    query = {
        "sf_culture": "en",
        "sf_site": SITE,
        "$filter": f"PublicationDateAndTime ge {mindate}T00:00:00Z and "
        f"PublicationDateAndTime lt {maxdate + timedelta(days=1)}T00:00:00Z",
        "$top": rules.api_page_size,
        "$count": "true",
        "$orderby": "PublicationDateAndTime desc",
        "$select": "Id,Title,ItemDefaultUrl,PublicationDateAndTime,Provider",
    }

    def page_url(number):
        return ENDPOINT + "?" + urlencode(query | {"$skip": (number - 1) * rules.api_page_size})

    candidates = {c["url"]: c for c in result["candidates"]}
    total, seen, seen_urls, previous_day = None, set(), set(), None
    result["listing_budget"] += rules.who_speeches_max_pages
    result["seed_count"] += 1
    result["discovery_method"] = VERSION + ":html_plus_api"
    for number in range(1, rules.who_speeches_max_pages + 1):
        url = page_url(number)
        page: JsonObject = {
            "url": url,
            "status": "running",
            "candidate_urls": [],
            "branch_id": "who_speeches",
        }
        result["listing_pages"].append(page)
        try:
            raw, digest = fetcher.fetch(url, checkpoint, save, response_format="json")
            page["raw_sha256"] = digest
            value = json.loads(raw)
            count, rows = value["@odata.count"], value["value"]
            if (
                type(count) is not int
                or count < 0
                or not isinstance(rows, list)
                or len(rows)
                != min(rules.api_page_size, max(0, count - (number - 1) * rules.api_page_size))
                or (total is not None and total != count)
            ):
                raise ValueError("WHO API count/page length changed or disagrees")
            total = count
            for index, row in enumerate(rows):
                native = str(UUID(row["Id"]))
                path = row["ItemDefaultUrl"]
                if (
                    row["Provider"] != PROVIDER
                    or native in seen
                    or not isinstance(path, str)
                    or not path.startswith("/")
                    or path.startswith("//")
                    or urlsplit(path).query
                    or urlsplit(path).fragment
                    or "/../" in path
                ):
                    raise ValueError("Unverified WHO provider, identity or article path")
                seen.add(native)
                decision = ConfiguredHTMLAdapter(source.resolved_html_rules).classify_url(
                    PREFIX + path, source.url or ""
                )
                if not decision.accepted or decision.url in seen_urls:
                    raise ValueError("WHO API article URL rejected or repeated")
                seen_urls.add(decision.url)
                timestamp = datetime.fromisoformat(
                    row["PublicationDateAndTime"].replace("Z", "+00:00")
                )
                if timestamp.tzinfo is None or timestamp.utcoffset() != timedelta(0):
                    raise ValueError("Unverified API calendar-date convention")
                day = timestamp.date()
                if not mindate <= day <= maxdate or (previous_day and day > previous_day):
                    raise ValueError("WHO API date filter/order disagrees")
                previous_day = day
                title = row["Title"]
                if not isinstance(title, str) or not title.strip():
                    raise ValueError("WHO API title missing")
                candidates.setdefault(decision.url, {"url": decision.url, "title": title})
                result["dates"].setdefault(decision.url, set()).add(str(day))
                result["date_evidence"].setdefault(decision.url, []).append(
                    {
                        "locator": f"json.value[{index}].PublicationDateAndTime",
                        "value": str(day),
                        "raw_sha256": digest,
                        "listing_url": url,
                    }
                )
                page["candidate_urls"].append(decision.url)
            page.update(
                status="completed",
                total_posts=total,
                returned_count=len(rows),
                candidate_count=len(rows),
                publication_dates_known=len(rows),
                stop_reason="api_totals_exhausted" if len(seen) == total else "next_api_page",
            )
            result["discovered_link_count"] += len(rows)
            if len(seen) == total:
                break
            if number == rules.who_speeches_max_pages:
                result["listing_gaps"].append(
                    {"url": url, "code": "who_api_inventory_truncated", "branch_id": "who_speeches"}
                )
                result["deferred_listing_urls"].append(page_url(number + 1))
        except IngestionError as exc:
            if exc.code in FATAL_STORAGE:
                raise
            page.update(status="failed", error_code=exc.code)
            result["listing_gaps"].append(
                {"url": url, "code": exc.code, "branch_id": "who_speeches"}
            )
            break
        except (ValueError, KeyError, TypeError, AttributeError):
            page.update(status="failed", error_code="who_api_inventory_invalid")
            result["listing_gaps"].append(
                {"url": url, "code": "who_api_inventory_invalid", "branch_id": "who_speeches"}
            )
            break
    result["candidates"] = list(candidates.values())
    result["discovery_complete"] = not result["listing_gaps"]
    return result


AGEING_URL = "https://www.who.int/health-topics/ageing"
AGEING_WIDGET_DECLARATION_RE = re.compile(rb'read:\s*"(/api/news/newsitems\?[^"<>]+)"')
AGEING_SITE = "15210d59-ad60-47ff-a542-7ed76645f0c7"
_DYNAMIC_WIDGET = re.compile(
    rb"read:\s*\{\s*url:\s*function\s*\(\s*\)\s*\{\s*return\s+"
    rb'"(/api/news/newsitems\?sf_provider=OpenAccessDataProvider&sf_culture=)"'
    rb"\s*\+\s*\(useDefaultCulture\s*\?\s*defaultCulture\s*:\s*pageCulture\)"
    rb'\s*\+\s*"(&sf_site=[^"<>]+)"\s*;\s*\}\s*\}'
)
_WIDGET_CALL = re.compile(
    rb'\}\)\("[\w-]+",\s*"[\w-]+",\s*"en",\s*"en",\s*'
    rb'"https://www\.who\.int/news/item",\s*"https://www\.who\.int/news/item"\);\s*\Z'
)


def ageing_widget_declarations(raw: bytes) -> list[bytes]:
    """Read the known English widget without executing page JavaScript."""
    paths = AGEING_WIDGET_DECLARATION_RE.findall(raw)
    for script in raw.split(b"<script")[1:]:
        body = script.partition(b"</script>")[0]
        if b"/api/news/newsitems?" not in body or b"useDefaultCulture" not in body:
            continue
        matches = list(_DYNAMIC_WIDGET.finditer(body))
        if not matches and AGEING_WIDGET_DECLARATION_RE.search(body):
            continue
        signature = (
            b"(function (listId, tmplId, pageCulture, defaultCulture, "
            b"pageDetailsUrl, defaultCultureDetailsUrl)"
        )
        if (
            len(matches) != 1
            or body.count(b"/api/news/newsitems?") != 1
            or signature not in body[: matches[0].start()]
            or not _WIDGET_CALL.search(body, matches[0].end())
        ):
            return []
        paths.append(matches[0][1] + b"en" + matches[0][2])
    return paths


AGEING_OFFICE = "48ddfd0b-6cf8-4498-afc0-e044db8d1c36"
AGEING_WIDGET_OFFICES = {
    AGEING_OFFICE,
    "8d7173b0-0289-4952-bb3c-6dba0db23f9e",
    "14c69b22-0ce3-44fa-8e41-dd30676e4e86",
    "581a52fd-3251-433e-8a10-28e2304aa2b9",
}
AGEING_QUERY = {
    "sf_provider": "OpenAccessDataProvider",
    "sf_culture": "en",
    "$top": "3",
    "$orderby": "PublicationDateAndTime desc",
    "$select": "Title,ItemDefaultUrl,FormatedDate,NewsType",
    "$filter": f"publishingoffices/any(s:s eq {AGEING_OFFICE})",
}


def ageing_widget_limit(path: str) -> int:
    """Require the same-origin news endpoint, verified offices and fields, newest first, up to three rows."""
    parsed = urlsplit(path)
    pairs = parse_qsl(parsed.query, keep_blank_values=True, strict_parsing=True)
    query = dict(pairs)
    if (
        parsed.path != "/api/news/newsitems"
        or parsed.scheme
        or parsed.netloc
        or "#" in path
        or any(ord(char) < 32 or ord(char) == 127 for char in path)
        or len(pairs) != len(query)
        or query.keys() - {"sf_site"} != AGEING_QUERY.keys()
        or query.get("sf_site", AGEING_SITE) != AGEING_SITE
    ):
        raise ValueError("Ageing widget endpoint or parameters changed")
    fields = {field.strip() for field in query["$select"].split(",")}
    if (
        query["sf_provider"] != AGEING_QUERY["sf_provider"]
        or query["sf_culture"] != AGEING_QUERY["sf_culture"]
        or " ".join(query["$orderby"].split()) != AGEING_QUERY["$orderby"]
        or not set(AGEING_QUERY["$select"].split(",")).issubset(fields)
        or not all(re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", field) for field in fields)
        or query["$top"] not in {"1", "2", "3"}
    ):
        raise ValueError("Ageing widget provider, fields, order or row limit changed")
    office_filter = re.fullmatch(
        r"publishingoffices/any\(\s*([a-z][a-z0-9_]*)\s*:\s*(.*?)\s*\)",
        query["$filter"].strip(),
        re.IGNORECASE | re.DOTALL,
    )
    if not office_filter:
        raise ValueError("Ageing widget office filter changed")
    alias, predicate = office_filter.groups()
    if predicate.startswith("(") and predicate.endswith(")"):
        predicate = predicate[1:-1].strip()
    offices = set()
    for term in re.split(r"\s+or\s+", predicate, flags=re.IGNORECASE):
        match = re.fullmatch(rf"{alias}\s+eq\s+([a-f0-9-]{{36}})", term, re.IGNORECASE)
        if not match:
            raise ValueError("Ageing widget office predicate changed")
        offices.add(match[1].lower())
    if AGEING_OFFICE not in offices or not offices <= AGEING_WIDGET_OFFICES:
        raise ValueError("Ageing widget office set changed")
    return int(query["$top"])


def resolve_ageing_landing_gaps(
    result: JsonObject, parent: JsonObject, raw: bytes, adapter: ConfiguredHTMLAdapter
) -> None:
    landing_codes = {gap["code"] for gap in result["listing_gaps"] if gap.get("url") == AGEING_URL}
    resolved = landing_codes & {"listing_no_article_candidates"}
    if "listing_links_truncated" in landing_codes:
        # The generic cap counts navigation links. Check only scoped article links
        # in the bounded landing response, with the same cap on eligible articles.
        known = set(parent["candidate_urls"])
        recovered: dict[str, str] = {}
        for node in ArticleTree(raw).root.nodes():
            href = node.attrs.get("href")
            if node.tag != "a" or not href or "#:" in href:
                continue
            decision = adapter.classify_url(href, AGEING_URL)
            if not decision.accepted or decision.url in known or decision.url in recovered:
                continue
            title = node.attrs.get("aria-label") or node.attrs.get("title") or node.text()
            if title.strip():
                recovered[decision.url] = " ".join(title.split())
            if len(known) + len(recovered) > MAX_LINKS:
                break
        else:
            resolved.add("listing_links_truncated")
            if recovered:
                record_ageing_landing_links(result, parent, raw, adapter, recovered)
    if resolved:
        parent["resolved_gap_codes"] = sorted(resolved)
        result["listing_gaps"] = [
            gap
            for gap in result["listing_gaps"]
            if gap.get("url") != AGEING_URL or gap["code"] not in resolved
        ]


def record_ageing_landing_links(
    result: JsonObject,
    parent: JsonObject,
    raw: bytes,
    adapter: ConfiguredHTMLAdapter,
    recovered: dict[str, str],
) -> None:
    date_values = adapter.listing_date_values(raw, AGEING_URL)
    known = {candidate["url"] for candidate in result["candidates"]}
    date_rule = adapter.rules.listing_date
    for url, title in recovered.items():
        if url not in known:
            result["candidates"].append({"url": url, "title": title})
        if date_rule:
            for value in sorted(date_values.get(url, [])):
                result["dates"].setdefault(url, set()).add(value)
                result["date_evidence"].setdefault(url, []).append(
                    {
                        "locator": f"listing:single-article-container {date_rule.selector.locator}",
                        "value": value,
                        "raw_sha256": parent["raw_sha256"],
                        "listing_url": AGEING_URL,
                    }
                )
    parent["recovered_candidate_urls"] = list(recovered)
    parent["candidate_urls"].extend(recovered)
    parent["candidate_count"] = len(parent["candidate_urls"])
    result["discovered_link_count"] += len(recovered)


def supplement_ageing_widget(
    result: JsonObject, source: Source, fetcher: HTMLFetcher, checkpoint: JsonObject, save: Callable
) -> JsonObject:
    """Read the landing's declared widget as a bounded snapshot of current membership.

    Missing or unsafe declarations and malformed payloads remain visible gaps.
    """
    from healthlab.signal.discovery import FATAL_STORAGE

    page: JsonObject = {
        "url": AGEING_URL,
        "status": "running",
        "candidate_urls": [],
        "branch_id": "who_ageing",
    }
    result["listing_pages"].append(page)
    result["listing_budget"] += 1
    result["seed_count"] += 1
    result["discovery_method"] = result.get("discovery_method", "html") + ":ageing_widget_1"
    try:
        parent = next(
            p
            for p in result["listing_pages"][:-1]
            if p["url"] == AGEING_URL and p.get("status") == "completed"
        )
        landing = fetcher.store.read(parent["raw_sha256"])
        declarations = set(ageing_widget_declarations(landing))
        if len(declarations) != 1:
            raise ValueError("Ageing news widget declaration missing or ambiguous")
        path = declarations.pop().decode("utf-8")
        limit = ageing_widget_limit(path)
        url = "https://www.who.int" + path
        page.update(url=url, declared_by=AGEING_URL, declaration_raw_sha256=parent["raw_sha256"])
        raw, digest = fetcher.fetch(url, checkpoint, save, response_format="json")
        page["raw_sha256"] = digest
        rows = json.loads(raw)["value"]
        if not isinstance(rows, list) or len(rows) != limit:
            raise ValueError("Ageing widget payload does not match the declared row count")
        additions, seen, previous_day = [], set(), None
        adapter = ConfiguredHTMLAdapter(source.resolved_html_rules)
        for index, row in enumerate(rows):
            path, title = row["ItemDefaultUrl"], row["Title"]
            if (
                not isinstance(path, str)
                or not re.fullmatch(r"/\d{2}-\d{2}-\d{4}-[a-z0-9-]+", path)
                or not isinstance(title, str)
                or not title.strip()
            ):
                raise ValueError("Unverified Ageing article identity")
            decision = adapter.classify_url("https://www.who.int/news/item" + path, AGEING_URL)
            day = parse_day(row["FormatedDate"], "%d %B %Y")
            path_day = datetime.strptime(path[1:11], "%d-%m-%Y").date().isoformat()
            if (
                not decision.accepted
                or decision.url in seen
                or day != path_day
                or (previous_day and day > previous_day)
            ):
                raise ValueError("Ageing widget URL/date/order disagrees")
            previous_day = day
            seen.add(decision.url)
            additions.append((decision.url, title, day, index))
        resolve_ageing_landing_gaps(result, parent, landing, adapter)
        candidates = {c["url"]: c for c in result["candidates"]}
        for url, title, day, index in additions:
            candidates.setdefault(url, {"url": url, "title": title})
            result["dates"].setdefault(url, set()).add(day)
            result["date_evidence"].setdefault(url, []).append(
                {
                    "locator": f"json.value[{index}].FormatedDate",
                    "value": day,
                    "raw_sha256": digest,
                    "listing_url": page["url"],
                }
            )
            page["candidate_urls"].append(url)
        result["candidates"] = list(candidates.values())
        result["discovered_link_count"] += len(rows)
        page.update(
            status="completed",
            returned_count=len(rows),
            candidate_count=len(rows),
            stop_reason="declared_top_three_snapshot",
            historical_membership_complete=False,
        )
    except IngestionError as exc:
        if exc.code in FATAL_STORAGE:
            raise
        page.update(status="failed", error_code=exc.code)
        result["listing_gaps"].append(
            {"url": page["url"], "code": exc.code, "branch_id": "who_ageing"}
        )
    except (ValueError, KeyError, TypeError, AttributeError, StopIteration):
        page.update(status="failed", error_code="who_ageing_widget_invalid")
        result["listing_gaps"].append(
            {"url": page["url"], "code": "who_ageing_widget_invalid", "branch_id": "who_ageing"}
        )
    result["discovery_complete"] = not result["listing_gaps"]
    return result
