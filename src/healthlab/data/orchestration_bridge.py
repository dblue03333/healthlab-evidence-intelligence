"""Private WSGI hosting adapter over durable native state; never starts a listener."""

import json
import logging
from collections.abc import Callable
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, cast

from healthlab.data.orchestration import round_id
from healthlab.data.orchestration_journal import Journal, OrchestrationError
from healthlab.editorial.review_bridge import EditorialBridge
from healthlab.store import RunStore

logger = logging.getLogger(__name__)


def bridge_application(
    connection_factory: Callable[..., Any], pins: dict, *, secret: bytes, audience: str
) -> Callable:
    """Host supplies its private binding, credentials and request authentication.

    Native HMAC/body/issuer/audience/round/version guards still run unchanged.
    Every request reacquires fenced stream ownership and uses a new disk cache.
    """

    def invoke(environ: dict, start_response: Callable) -> list[bytes]:
        with (
            connection_factory() as connection,
            TemporaryDirectory(prefix="healthlab-native-") as work,
        ):
            op = "weekly-v2:" + pins["stream"] + ":" + pins["cutoff"][:10]
            j = Journal(connection, pins["stream"], op)
            with j.claim(pins):
                if j.data["state"] != "complete" or not j.data.get("issue_id"):
                    raise OrchestrationError("orchestration_handoff_not_ready")
                # A journal checkpoint created by run() is the only binding authority.
                source = Path(work) / "source"
                from healthlab.data.orchestration_store import DurableRunStore

                class LazyNative:
                    cache: DurableRunStore | None = None

                    def __getattr__(self, name: str) -> Any:
                        # The existing signed adapter verifies the command before
                        # the first native store operation/materialization.
                        if self.cache is None:
                            DurableRunStore(source, j, "source")
                            self.cache = DurableRunStore(Path(work) / "native", j, "native", source)
                        return getattr(self.cache, name)

                app = EditorialBridge(
                    cast(RunStore, LazyNative()),
                    secret=secret,
                    audience=audience,
                    bindings={round_id(op): j.data["issue_id"]},
                    enabled=True,
                )
                return app(environ, start_response)

    def application(environ: dict, start_response: Callable) -> list[bytes]:
        responses: list[tuple[str, list[tuple[str, str]]]] = []

        def capture(status: str, headers: list[tuple[str, str]]) -> None:
            responses.append((status, headers))

        try:
            # Do not acknowledge native success until the claim and connection
            # have exited successfully. A failure here is an uncertain outcome.
            body = invoke(environ, capture)
            if len(responses) != 1:
                raise ValueError("invalid_private_bridge_response")
            status, headers = responses[0]
        except Exception as exc:
            # Transport/driver exceptions can include DSNs or parameters. Never
            # hand those exceptions to an HTTP server's default error renderer.
            logger.error("editorial_host_failure type=%s", type(exc).__name__)
            # Only the claim raises "busy", before the command can read or write.
            busy = isinstance(exc, OrchestrationError) and exc.code == "orchestration_busy"
            code = "editor_busy" if busy and not responses else "editorial_bridge_unavailable"
            body = [json.dumps({"status": code}).encode()]
            status = "409 Conflict" if code == "editor_busy" else "503 Service Unavailable"
            headers = [
                ("Content-Type", "application/json; charset=utf-8"),
                ("Cache-Control", "private, no-store"),
                ("Content-Length", str(len(body[0]))),
            ]
        start_response(status, headers)
        return body

    return application
