"""Run the collection adapters' public discovery and compare structural facts."""

import fcntl
import hashlib
import json
import logging
import os
import stat
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from datetime import date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated, Literal
from urllib.parse import parse_qsl, urlsplit
from zoneinfo import ZoneInfo

import httpx
from pydantic import Field

from healthlab.common import JsonObject, configure_logging, utc_now, write_text_atomic
from healthlab.models import Contract, IngestionError
from healthlab.signal.contracts import Registry, Source
from healthlab.signal.hcm_search import SEARCH_GRID_ID, SEARCH_TOTAL_ID
from healthlab.signal.html_tree import ArticleTree
from healthlab.signal.source_adapters import source_adapter_for
from healthlab.signal.source_http import FetchPolicy, HTMLFetcher, source_client
from healthlab.signal.who_inventory import AGEING_QUERY, AGEING_URL, AGEING_WIDGET_DECLARATION_RE
from healthlab.store import RunStore, sync_directory

logger = logging.getLogger(__name__)
VERSION = "source-canary-1"
STATE_VERSION = "source-canary-state-1"
MISSING = "missing"
NO_ROWS = "no_rows"
DIGEST = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]


class Baseline(Contract):
    sha256: DIGEST
    facts: JsonObject
    checked_at: str


class Observation(Contract):
    sha256: DIGEST | None
    gap_codes: list[str]


class CanaryState(Contract):
    state_version: Literal["source-canary-state-1"]
    baselines: dict[str, Baseline]
    last_runs: list[dict[str, Observation]] = Field(max_length=8)


@contextmanager
def _state_lock(path: Path) -> Iterator[None]:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _load_state(path: Path) -> CanaryState:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return CanaryState(state_version=STATE_VERSION, baselines={}, last_runs=[])
    if (
        not stat.S_ISREG(info.st_mode)
        or stat.S_IMODE(info.st_mode) != 0o600
        or info.st_uid != os.getuid()
    ):
        raise ValueError("Unsafe canary state file")
    state = CanaryState.model_validate_json(path.read_bytes())
    if any(saved.sha256 != _digest(saved.facts) for saved in state.baselines.values()):
        raise ValueError("Invalid canary state fingerprint")
    return state


def _write_state(path: Path, state: CanaryState) -> None:
    write_text_atomic(path, state.model_dump_json(indent=2) + "\n")
    sync_directory(path.parent)


def _canonical(value: object) -> str:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
    )


def _digest(value: object) -> str:
    return hashlib.sha256(_canonical(value).encode()).hexdigest()


def _fingerprint(facts: JsonObject, baseline: Baseline | None) -> tuple[JsonObject, JsonObject]:
    facts = facts.copy()
    previous = baseline.facts if baseline else {}
    changed_parts = []
    for name in sorted(facts.keys() | previous.keys()):
        old, new = previous.get(name), facts.get(name)
        if new == NO_ROWS and old is not None and old not in (MISSING, NO_ROWS):
            facts[name] = old
        if baseline is not None and old != new and NO_ROWS not in (old, new):
            changed_parts.append(name)
    return {
        "sha256": _digest(facts),
        "baseline_sha256": baseline.sha256 if baseline else None,
        "changed": bool(changed_parts) if baseline else None,
        "changed_parts": changed_parts,
    }, facts


def _object_paths(value: JsonObject, prefix: tuple[str, ...] = ()) -> Iterator[tuple[str, ...]]:
    for key, child in value.items():
        path = (*prefix, key)
        yield path
        if isinstance(child, dict):
            yield from _object_paths(child, path)


def _who_json(payloads: list[object]) -> JsonObject:
    top_paths: set[tuple[str, ...]] = set()
    row_paths: set[tuple[str, ...]] = set()
    errors: set[str] = set()
    row_count = 0
    for payload in payloads:
        if not isinstance(payload, dict):
            errors.add("invalid_json" if payload == "invalid_json" else "non_object")
            continue
        top_paths.update(_object_paths(payload))
        rows = payload.get("value")
        if not isinstance(rows, list):
            errors.add("non_array_rows")
            continue
        row_count += len(rows)
        for row in rows:
            if isinstance(row, dict):
                row_paths.update(_object_paths(row))
            else:
                errors.add("non_object_rows")
    top: object = [list(path) for path in sorted(top_paths)]
    row_keys: object = [list(path) for path in sorted(row_paths)] if row_count else NO_ROWS
    if errors:
        row_keys = {"key_paths": row_keys, "shape": sorted(errors)}
        if not top_paths:
            top = sorted(errors)
    return {"top_level_key_paths": top, "row_key_paths": row_keys}


def _moh_json(payload: object) -> JsonObject:
    array = payload if isinstance(payload, list) else []
    inventory = [item for item in array if isinstance(item, dict)]
    rows = [
        row for item in inventory if isinstance(item.get("ITEMS"), list) for row in item["ITEMS"]
    ]
    keys = sorted({key for row in rows if isinstance(row, dict) for key in row})
    if not inventory or any(not isinstance(item.get("ITEMS"), list) for item in inventory):
        row_keys: object = {"keys": keys, "shape": "non_array_rows"}
    elif any(not isinstance(row, dict) for row in rows):
        row_keys = {"keys": keys, "shape": "non_object_rows"}
    else:
        row_keys = keys if rows else NO_ROWS
    shape = payload if payload == "invalid_json" else type(payload).__name__
    return {
        "top_level_shape": [shape, sorted({type(item).__name__ for item in array})],
        "inventory_keys": sorted({key for item in inventory for key in item}),
        "item_row_keys": row_keys,
    }


def _decode_json(raw: bytes) -> object:
    try:
        return json.loads(raw)
    except (ValueError, RecursionError):
        # The adapter owns the gap code. Record only that this response was unreadable.
        return "invalid_json"


def _declarations(raw: bytes | None) -> JsonObject:
    if raw is None:
        return {"widget_declaration_count": MISSING, "widget_declaration": MISSING}
    matches = AGEING_WIDGET_DECLARATION_RE.findall(raw)
    declarations: list[JsonObject] = []
    for match in sorted(set(matches)):
        try:
            parsed = urlsplit(match.decode("utf-8"))
        except ValueError:
            declarations.append({"shape": "invalid_declaration"})
            continue
        query = [
            [key, value if key in AGEING_QUERY else "sha256:" + _digest_query_value(value)]
            for key, value in parse_qsl(parsed.query, keep_blank_values=True)
        ]
        declarations.append({"path": parsed.path, "query": sorted(query)})
    unique = {_canonical(declaration): declaration for declaration in declarations}
    return {
        "widget_declaration_count": len(matches),
        "widget_declaration": [unique[key] for key in sorted(unique)],
    }


def _digest_query_value(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]


def _bucket(count: int) -> str:
    return str(count) if count < 2 else "2+"


def _search_buckets(raw: bytes) -> dict[str, str]:
    nodes = list(ArticleTree(raw).root.nodes())
    buckets = {
        name: _bucket(sum(node.attrs.get("id") == element_id for node in nodes))
        for name, element_id in (
            ("total_container", SEARCH_TOTAL_ID),
            ("result_container", SEARCH_GRID_ID),
        )
    }
    for field in ("__VIEWSTATE", "__EVENTVALIDATION"):
        buckets[field] = _bucket(
            sum(
                node.tag == "input"
                and node.attrs.get("type") == "hidden"
                and node.attrs.get("name") == field
                and bool(node.attrs.get("value"))
                for node in nodes
            )
        )
    return buckets


def _branch_facts(store: RunStore, pages: list[JsonObject], branch: str) -> JsonObject:
    digests = [p.get("raw_sha256") for p in pages if p.get("branch_id") == branch]
    raw = [store.read(digest) for digest in digests if digest]
    partial = len(raw) < len(digests)
    if branch == "hcm_c1780":
        buckets = [_search_buckets(body) for body in raw]
        return {
            name: sorted({page[name] for page in buckets} | ({MISSING} if partial else set()))
            if raw
            else MISSING
            for name in ("total_container", "result_container", "__VIEWSTATE", "__EVENTVALIDATION")
        }
    if not raw:
        return {"top_level_key_paths": MISSING, "row_key_paths": MISSING}
    facts = _who_json([_decode_json(body) for body in raw])
    if partial:
        return {
            name: {"observed": value, "unfetched_page": MISSING} for name, value in facts.items()
        }
    return facts


def _fingerprint_facts(source: Source, store: RunStore, pages: list[JsonObject]) -> JsonObject:
    rules = source.html_discovery
    if rules and rules.moh_portal_categories:
        categories = {p["category_id"]: p.get("raw_sha256") for p in pages}
        facts = {}
        for category in rules.moh_portal_categories:
            digest = categories.get(category)
            observed = (
                _moh_json(_decode_json(store.read(digest)))
                if digest
                else dict.fromkeys(("top_level_shape", "inventory_keys", "item_row_keys"), MISSING)
            )
            facts.update({f"category.{category}.{key}": value for key, value in observed.items()})
    else:
        html_pages = {p["url"]: p.get("raw_sha256") for p in pages if not p.get("branch_id")}
        seeds = dict.fromkeys([source.url, *(rules.additional_listing_urls if rules else [])])
        date_rule = source.resolved_html_rules.listing_date
        selectors = {
            "chronological_scope": rules.chronological_scope if rules else None,
            "pagination_selector": rules.pagination_selector if rules else None,
            "listing_date": date_rule.selector if date_rule else None,
        }
        facts = {}
        ageing_raw = None
        for index, seed in enumerate(seeds, 1):
            digest = html_pages.get(seed)
            raw = store.read(digest) if digest else None
            if seed == AGEING_URL:
                ageing_raw = raw
            nodes = list(ArticleTree(raw).root.nodes()) if raw is not None else []
            for name, selector in selectors.items():
                if selector is None:
                    continue
                count = sum(selector.matches(node) for node in nodes)
                value = ("1+" if count else "0") if name == "listing_date" else _bucket(count)
                facts[f"seed_{index}.{name}"] = value if raw is not None else MISSING
        if rules and rules.who_ageing_widget:
            facts.update(_declarations(ageing_raw))
            observations = _branch_facts(store, pages, "who_ageing")
            facts.update({f"widget_json.{key}": value for key, value in observations.items()})
        if rules and rules.who_speeches_api:
            observations = _branch_facts(store, pages, "who_speeches")
            facts.update({f"speeches_json.{key}": value for key, value in observations.items()})
        if rules and rules.hcm_search_inventory:
            observations = _branch_facts(store, pages, "hcm_c1780")
            facts.update({f"search.{key}": value for key, value in observations.items()})
    return {f"{source.source_id}.{key}": value for key, value in facts.items()}


def _new_source_result(source: Source) -> JsonObject:
    return {
        "source_id": source.source_id,
        "status": "ok",
        "gap_codes": [],
        "counts": {
            "candidates": 0,
            "in_window_candidates": 0,
            "discovered_links": 0,
            "listing_pages": 0,
            "failed_pages": 0,
        },
    }


def _source_error(result: JsonObject, exc: Exception) -> None:
    if isinstance(exc, IngestionError):
        result["gap_codes"].append(exc.code)
    else:
        result["gap_codes"].append("canary_discovery_error")
        result["error_type"] = type(exc).__name__


def _observe_source(
    source: Source, store: RunStore, client: httpx.Client, *, mindate: date, maxdate: date
) -> tuple[JsonObject, JsonObject]:
    result = _new_source_result(source)
    pages: list[JsonObject] = []
    try:
        fetcher = HTMLFetcher(
            client, store, FetchPolicy(), max_bytes=source.html_max_response_bytes
        )
        discovery: JsonObject = source_adapter_for(source).discover(
            store,
            fetcher,
            {"responses": {}, "http_attempts": []},
            lambda: None,
            mindate=mindate,
            maxdate=maxdate,
        )
        candidates, pages = discovery["candidates"], discovery["listing_pages"]
        result["gap_codes"] = [gap["code"] for gap in discovery["listing_gaps"]]
        dates = discovery["dates"]
        start, end = mindate.isoformat(), maxdate.isoformat()
        in_window = 0
        for candidate in candidates:
            days = dates.get(candidate["url"], set())
            if len(days) > 1:
                # Collection fails this candidate with the same code (html_sources.py).
                result["gap_codes"].append("html_date_conflict")
            elif len(days) == 1 and start <= next(iter(days)) <= end:
                in_window += 1
        result["counts"].update(
            candidates=len(candidates),
            in_window_candidates=in_window,
            discovered_links=discovery["discovered_link_count"],
            listing_pages=len(pages),
            failed_pages=sum(page["status"] == "failed" for page in pages),
        )
    except Exception as exc:
        # A source failure must not abort other sources or expose adapter input.
        _source_error(result, exc)
    try:
        facts = _fingerprint_facts(source, store, pages)
    except Exception as exc:
        # A local read or structural inspection failure makes this source unfit as a baseline.
        _source_error(result, exc)
        facts = _fingerprint_facts(source, store, [])
    result["gap_codes"] = sorted(set(result["gap_codes"]))
    if result["gap_codes"]:
        result["status"] = "gap"
        for code in result["gap_codes"]:
            logger.warning(
                "source_id=%s code=%s error_type=%s",
                source.source_id,
                code,
                result.get("error_type", "None"),
            )
    return result, facts


@contextmanager
def _quiet_http() -> Iterator[None]:
    names = ("httpx", "httpcore")
    noisy = [logging.getLogger(name) for name in names]
    noisy.extend(
        logging.getLogger(name)
        for name in tuple(logging.root.manager.loggerDict)
        if name.startswith(("httpx.", "httpcore."))
    )
    levels = [lib.level for lib in noisy]
    for lib in noisy:
        lib.setLevel(logging.CRITICAL + 1)
    try:
        yield
    finally:
        for lib, level in zip(noisy, levels, strict=True):
            lib.setLevel(level)


def _envelope(mindate: date, maxdate: date) -> JsonObject:
    return {
        "canary_version": VERSION,
        "checked_at": utc_now(),
        "window": {"mindate": mindate.isoformat(), "maxdate": maxdate.isoformat()},
        "status": "ok",
        "fingerprint_changed": False,
        "sources": [],
    }


def run_source_canary(
    registry: Registry,
    state_path: Path,
    *,
    mindate: date,
    maxdate: date,
    client_factory: Callable[[], httpx.Client] | None = None,
) -> tuple[JsonObject, int]:
    if mindate > maxdate:
        raise ValueError("Invalid canary window")
    enabled = [source for source in registry.sources if source.enabled]
    make_client = client_factory or source_client
    with _state_lock(state_path):
        state = _load_state(state_path)
        result = _envelope(mindate, maxdate)
        with (
            TemporaryDirectory(prefix="healthlab-source-canary-") as root,
            _quiet_http(),
            make_client() if any(s.kind == "html" for s in enabled) else nullcontext() as client,
        ):
            store = RunStore(Path(root))
            for source in enabled:
                if source.kind != "html":
                    outcome = _new_source_result(source)
                    outcome.update(
                        status="skipped",
                        gap_codes=["canary_kind_unsupported"],
                        fingerprint={
                            "sha256": None,
                            "baseline_sha256": None,
                            "changed": None,
                            "changed_parts": [],
                        },
                    )
                else:
                    assert client is not None
                    outcome, facts = _observe_source(
                        source, store, client, mindate=mindate, maxdate=maxdate
                    )
                    fingerprint, facts = _fingerprint(facts, state.baselines.get(source.source_id))
                    outcome["fingerprint"] = fingerprint
                    if outcome["status"] == "ok":
                        state.baselines[source.source_id] = Baseline(
                            sha256=fingerprint["sha256"],
                            facts=facts,
                            checked_at=result["checked_at"],
                        )
                result["sources"].append(outcome)
        result["status"] = "gap" if any(s["status"] == "gap" for s in result["sources"]) else "ok"
        result["fingerprint_changed"] = any(s["fingerprint"]["changed"] for s in result["sources"])
        if all(s["status"] == "skipped" for s in result["sources"]):
            # A scheduled run that checked nothing must not look green.
            result.update(status="gap", error_code="canary_no_sources_checked")
            logger.error("code=canary_no_sources_checked")
        state.last_runs = [
            *state.last_runs[-7:],
            {
                s["source_id"]: Observation(
                    sha256=s["fingerprint"]["sha256"], gap_codes=s["gap_codes"]
                )
                for s in result["sources"]
            },
        ]
        _write_state(state_path, state)
    return result, 1 if result["status"] == "gap" else 3 if result["fingerprint_changed"] else 0


def canary_command(
    registry_path: Path,
    state_path: Path,
    *,
    mindate_arg: str | None,
    maxdate_arg: str | None,
    storage_config: Path | None,
) -> tuple[JsonObject, int]:
    today = datetime.now(ZoneInfo("Asia/Ho_Chi_Minh")).date()
    mindate, maxdate = today - timedelta(days=7), today
    try:
        configure_logging()
        if storage_config is not None:
            raise IngestionError(
                "canary_storage_config_refused", "Canary uses a temporary local store"
            )
        mindate = date.fromisoformat(mindate_arg) if mindate_arg is not None else mindate
        maxdate = date.fromisoformat(maxdate_arg) if maxdate_arg is not None else maxdate
        registry = Registry.model_validate_json(registry_path.read_bytes())
        return run_source_canary(registry, state_path, mindate=mindate, maxdate=maxdate)
    except Exception as exc:
        # CLI failures may contain configuration, paths or HTTP details. Keep only code and type.
        code = exc.code if isinstance(exc, IngestionError) else "canary_configuration_or_io"
        logger.error("code=%s error_type=%s", code, type(exc).__name__)
        return _envelope(mindate, maxdate) | {
            "status": "gap",
            "error_code": code,
            "error_type": type(exc).__name__,
        }, 1
