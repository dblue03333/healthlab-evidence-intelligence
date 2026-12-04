"""Owned-loopback-only PostgreSQL acceptance, with no model/mail/cloud credentials."""

import argparse
import os
import sys
from urllib.parse import urlsplit

import pytest


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--test", default="tests/test_orchestration_postgres.py")
    args = parser.parse_args()
    if not (
        args.test == "tests/test_orchestration_postgres.py"
        or args.test.startswith("tests/test_orchestration_postgres.py::")
    ):
        parser.error("Only this task's synthetic orchestration suite may be selected")
    dsn = os.environ.get("HEALTHLAB_TEST_POSTGRES_DSN", "")
    if urlsplit(dsn).hostname != "127.0.0.1":
        raise SystemExit("An owned disposable loopback PostgreSQL fixture is required")

    def guard(event: str, values: tuple) -> None:
        if event == "socket.getaddrinfo" and values[0] == "127.0.0.1":
            return
        if (
            event == "socket.connect"
            and isinstance(values[1], tuple)
            and values[1][0] == "127.0.0.1"
        ):
            return
        if event in {"socket.connect", "socket.getaddrinfo", "socket.sendto", "socket.sendmsg"}:
            raise RuntimeError("orchestration_acceptance_external_connection_blocked")

    sys.addaudithook(guard)
    return int(pytest.main(["-q", args.test]))


if __name__ == "__main__":
    raise SystemExit(main())
