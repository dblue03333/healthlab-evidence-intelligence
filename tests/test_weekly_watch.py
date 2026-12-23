import json
import os
from datetime import datetime, timedelta

import pytest

from healthlab.data import weekly_watch
from healthlab.data.weekly_watch import problems

STREAMS = ["hl-main", "hl-fallback"]
FRIDAY = datetime.fromisoformat("2026-12-25T17:00:00+07:00")
SATURDAY = FRIDAY + timedelta(hours=19)
EMPTY = {"operations": {}, "attempts": [], "rounds": []}
DONE = {"state": "complete", "last_error": None}


def codes(snapshot, now=SATURDAY, streams=STREAMS):
    found = problems({**EMPTY, **snapshot}, streams, now, grace_hours=19, due_hours=48)
    return [p["code"] for p in found]


def test_a_week_that_never_started_is_reported_only_after_the_grace_time():
    assert codes({}, SATURDAY - timedelta(seconds=1)) == []
    assert codes({}) == ["weekly_run_missing"]
    assert codes({}, streams=[]) == []


def test_only_the_fallback_ran():
    assert codes({"operations": {"hl-main": DONE}}) == []
    assert codes({"operations": {"hl-fallback": DONE}}) == ["weekly_main_missing"]
    quiet = {"state": "no_new_items", "last_error": None}
    assert codes({"operations": {"hl-main": quiet}}) == []


def test_a_stopped_run_names_its_state_but_never_free_text():
    def report(error):
        row = {"state": "native_prepared", "last_error": error}
        return problems(
            {**EMPTY, "operations": {"hl-main": row}},
            STREAMS,
            SATURDAY,
            grace_hours=19,
            due_hours=48,
        )[0]

    assert report("orchestration_budget_exceeded")["last_error"] == "orchestration_budget_exceeded"
    assert report("could not connect to postgresql://user:pw@host")["last_error"] is None
    assert report(None)["code"] == "weekly_run_incomplete"


def test_unknown_ai_call_is_reported_at_any_time():
    row = ("hl-main", "weekly-v2:hl-main:2026-12-18", 2)
    assert codes({"attempts": [row]}, FRIDAY) == ["ai_call_unknown"]


@pytest.mark.parametrize(
    ("hours", "missing", "expected"),
    [
        (-49, 5, []),
        (-48, 5, ["review_due_soon"]),
        (-1, 0, []),
        (0, 5, ["review_overdue"]),
        (0, 0, ["review_waiting_for_seal"]),
    ],
)
def test_review_deadline(hours, missing, expected):
    due = FRIDAY
    snapshot = {"rounds": [("round", due, 92, missing)]}
    assert codes(snapshot, due + timedelta(hours=hours), streams=[]) == expected


def test_a_round_without_articles_is_not_called_finished():
    assert codes({"rounds": [("round", SATURDAY, 0, 0)]}, streams=[]) == ["review_round_empty"]


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["--rounds-only", "--stream", "hl-main"],
        ["--stream", "hl-main", "--stream", "hl-main"],
        ["--stream", "Not Valid"],
        ["--rounds-only", "--due-hours", "-1"],
        ["--rounds-only"],
    ],
)
def test_bad_arguments_or_no_database_fail_closed(argv, monkeypatch, capsys):
    monkeypatch.delenv("HEALTHLAB_ORCHESTRATION_DATABASE_URL", raising=False)
    assert weekly_watch.main(argv) == 1
    assert json.loads(capsys.readouterr().out) == {
        "status": "failed",
        "error_code": "weekly_watch_failed",
    }


def test_the_connection_string_never_reaches_the_log(monkeypatch, capsys):
    secret = "postgresql://user:hunter2@127.0.0.1:1/nowhere"
    monkeypatch.setitem(os.environ, "HEALTHLAB_ORCHESTRATION_DATABASE_URL", secret)
    assert weekly_watch.main(["--rounds-only"]) == 1
    output = capsys.readouterr()
    assert "hunter2" not in output.out + output.err
