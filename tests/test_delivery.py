"""What happens to the work when its events cannot be delivered: nothing."""

from __future__ import annotations

import json
import sys
import threading
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from art30_emit import declare
from art30_emit.__main__ import main


class Backend:
    """A lineage backend that refuses the event types it is told to.

    It answers 400 rather than dropping the connection, because the client
    retries a lost connection for several seconds and a refusal not at all.
    """

    def __init__(self) -> None:
        self.refuse: set[str] = set()
        self.accepted: list[str] = []


@pytest.fixture
def backend(events: Callable[[], list[dict]], monkeypatch: pytest.MonkeyPatch) -> Iterator[Backend]:
    state = Backend()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            event = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            refused = event["eventType"] in state.refuse
            if not refused:
                state.accepted.append(event["eventType"])
            self.send_response(400 if refused else 200)
            self.end_headers()

        def log_message(self, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("OPENLINEAGE_URL", f"http://127.0.0.1:{server.server_port}")
    yield state
    server.shutdown()
    server.server_close()


def _wrap(code: str, *flags: str) -> int:
    return main(["--job", "demo/hello", *flags, "--", sys.executable, "-c", code])


def test_the_command_runs_when_start_cannot_be_sent(backend: Backend, tmp_path: Path) -> None:
    backend.refuse = {"START"}
    marker = tmp_path / "ran"

    assert _wrap(f"open({str(marker)!r}, 'w').close()") == 0
    assert marker.exists()
    assert backend.accepted == ["COMPLETE"]


def test_a_successful_command_stays_successful_when_complete_cannot_be_sent(
    backend: Backend,
) -> None:
    backend.refuse = {"COMPLETE"}

    assert _wrap("pass") == 0


def test_a_failed_command_keeps_its_exit_status_when_fail_cannot_be_sent(backend: Backend) -> None:
    backend.refuse = {"FAIL"}

    assert _wrap("raise SystemExit(3)") == 3


def test_the_work_in_declare_runs_when_nothing_can_be_sent(backend: Backend) -> None:
    backend.refuse = {"START", "COMPLETE"}
    ran = []

    with declare("demo/hello"):
        ran.append(True)

    assert ran == [True]


def test_the_original_exception_survives_when_fail_cannot_be_sent(backend: Backend) -> None:
    backend.refuse = {"FAIL"}

    with pytest.raises(KeyError, match="original"), declare("demo/hello"):
        raise KeyError("original")


def test_an_event_that_was_not_sent_is_reported(
    backend: Backend, caplog: pytest.LogCaptureFixture
) -> None:
    """Silence would leave a gap in the record that nobody knows to look for."""
    backend.refuse = {"COMPLETE"}

    with declare("demo/hello"):
        pass

    assert "COMPLETE event for demo/hello was not sent" in caplog.text


def test_a_broken_client_configuration_does_not_stop_the_work(
    events: Callable[[], list[dict]], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config = tmp_path / "openlineage.yml"
    config.write_text("transport:\n  type: no-such-transport\n")
    monkeypatch.setenv("OPENLINEAGE_CONFIG", str(config))
    ran = []

    with declare("demo/hello"):
        ran.append(True)

    assert ran == [True]


def test_strict_refuses_to_run_work_whose_start_cannot_be_sent(
    backend: Backend, tmp_path: Path
) -> None:
    backend.refuse = {"START"}
    marker = tmp_path / "ran"

    with pytest.raises(SystemExit, match="START event for demo/hello was not sent"):
        _wrap(f"open({str(marker)!r}, 'w').close()", "--strict")
    assert not marker.exists()


def test_strict_raises_when_complete_cannot_be_sent(backend: Backend) -> None:
    backend.refuse = {"COMPLETE"}

    with (
        pytest.raises(RuntimeError, match="COMPLETE event for demo/hello was not sent"),
        declare("demo/hello", strict=True),
    ):
        pass


def test_strict_never_hides_the_failure_of_the_work_itself(backend: Backend) -> None:
    backend.refuse = {"FAIL"}

    assert _wrap("raise SystemExit(3)", "--strict") == 3
    with pytest.raises(KeyError, match="original"), declare("demo/hello", strict=True):
        raise KeyError("original")


@pytest.mark.parametrize("value", ["1", "true"])
def test_strict_can_be_set_for_every_job_at_once(
    backend: Backend, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    backend.refuse = {"COMPLETE"}
    monkeypatch.setenv("ART30_EMIT_STRICT", value)

    with pytest.raises(SystemExit, match="was not sent"):
        _wrap("pass")


def test_strict_set_to_zero_is_off(backend: Backend, monkeypatch: pytest.MonkeyPatch) -> None:
    backend.refuse = {"COMPLETE"}
    monkeypatch.setenv("ART30_EMIT_STRICT", "0")

    assert _wrap("pass") == 0


def test_a_malformed_declaration_is_still_refused_before_the_work_starts(backend: Backend) -> None:
    """Only delivery is forgiven. A dataset nobody can find is the caller's to fix."""
    ran = []

    with pytest.raises(ValueError, match="namespace/name"), declare("demo/hello", reads=["orders"]):
        ran.append(True)

    assert ran == []
