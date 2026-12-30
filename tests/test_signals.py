"""A wrapper that is told to stop passes that on, and records how the run ended.

These run the wrapper as a process of its own, because a signal goes to a process.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX signals")

WRAPPER = [sys.executable, "-m", "art30_emit", "--job", "demo/hello", "--", sys.executable, "-c"]

#: Says when it is up, so a test never signals a command that has not started.
WAIT = "import pathlib; pathlib.Path(sys.argv[1]).touch(); time.sleep({seconds})"


def _until_ready(process: subprocess.Popen[bytes], ready: Path) -> None:
    deadline = time.monotonic() + 20
    while not ready.exists():
        assert process.poll() is None, "the wrapper ended before its command started"
        assert time.monotonic() < deadline, "the command never started"
        time.sleep(0.02)


def _start(
    tmp_path: Path, setup: str, *, seconds: float = 30, before: Sequence[str] = ()
) -> subprocess.Popen[bytes]:
    ready = tmp_path / "ready"
    code = f"import signal, sys, time; {setup}; {WAIT.format(seconds=seconds)}"
    # A session of its own, so there is no terminal and a signal sent to the
    # wrapper reaches nothing else unless the wrapper passes it on.
    process = subprocess.Popen(
        [*before, *WRAPPER, code, str(ready)], start_new_session=True, cwd=tmp_path
    )
    _until_ready(process, ready)
    return process


@pytest.mark.parametrize("name", ["SIGTERM", "SIGINT", "SIGHUP"])
def test_a_stop_signal_reaches_the_command_and_the_run_ends_in_fail(
    events: Callable[[], list[dict]], tmp_path: Path, name: str
) -> None:
    number = getattr(signal, name)
    # Default handling restored in the command, so that Python's own
    # KeyboardInterrupt does not turn SIGINT into an ordinary exit status.
    process = _start(tmp_path, f"signal.signal(signal.{name}, signal.SIG_DFL)")

    process.send_signal(number)

    assert process.wait(timeout=10) == 128 + number
    assert [event["eventType"] for event in events()] == ["START", "FAIL"]
    assert name in events()[-1]["run"]["facets"]["errorMessage"]["message"]


def test_ctrl_c_in_a_terminal_reaches_the_command_once(
    events: Callable[[], list[dict]], tmp_path: Path
) -> None:
    """The terminal already sends it to both, and a second one often means *now*."""
    ready = tmp_path / "ready"
    code = (
        "import pathlib, signal, sys, time; seen = []; "
        "signal.signal(signal.SIGINT, lambda *_: seen.append(1)); "
        "pathlib.Path(sys.argv[1]).touch(); time.sleep(1); sys.exit(40 + len(seen))"
    )
    # A helper gives the wrapper a terminal of its own and types into it what
    # arrives on stdin. Forking for one here would do so in a threaded process.
    helper = "import os, pty, sys; sys.exit(os.waitstatus_to_exitcode(pty.spawn(sys.argv[1:])))"
    terminal = subprocess.Popen(
        [sys.executable, "-c", helper, *WRAPPER, code, str(ready)],
        stdin=subprocess.PIPE,
        start_new_session=True,
    )
    assert terminal.stdin is not None
    _until_ready(terminal, ready)

    terminal.stdin.write(b"\x03")
    terminal.stdin.flush()

    assert terminal.wait(timeout=10) == 41
    terminal.stdin.close()
    assert [event["eventType"] for event in events()] == ["START", "FAIL"]


def test_a_command_that_stops_cleanly_when_asked_is_complete(
    events: Callable[[], list[dict]], tmp_path: Path
) -> None:
    """What the command makes of the signal is its decision; the wrapper reports it."""
    process = _start(tmp_path, "signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))")

    process.send_signal(signal.SIGTERM)

    assert process.wait(timeout=10) == 0
    assert [event["eventType"] for event in events()] == ["START", "COMPLETE"]


def test_a_signal_the_caller_ignores_stays_ignored(
    events: Callable[[], list[dict]], tmp_path: Path
) -> None:
    """`nohup` works by ignoring SIGHUP, which a handler of our own would undo."""
    process = _start(tmp_path, "pass", seconds=1, before=["nohup"])

    process.send_signal(signal.SIGHUP)

    assert process.wait(timeout=10) == 0
    assert [event["eventType"] for event in events()] == ["START", "COMPLETE"]


def test_a_command_killed_by_a_signal_exits_as_a_shell_would_report_it(
    events: Callable[[], list[dict]],
) -> None:
    code = "import os, signal; os.kill(os.getpid(), signal.SIGKILL)"
    done = subprocess.run([*WRAPPER, code], check=False)

    assert done.returncode == 128 + signal.SIGKILL
    assert "SIGKILL" in events()[-1]["run"]["facets"]["errorMessage"]["message"]
