"""The command wrapper.

    art30-emit --job acme.crm/consent-sync \\
        --purpose customer-administration --legal-basis contract \\
        --reads warehouse/crm_raw.consent_events \\
        --writes warehouse/crm_curated.consent_state \\
        -- python sync.py

The wrapper exists for the work an import cannot reach: a stored procedure
called from a shell script, a cron job, an SSIS step, a binary somebody compiled
in 2014. It runs the command unchanged, forwards its exit status, and emits FAIL
rather than COMPLETE when that status is non-zero.

A signal that asks the wrapper to stop is passed on to the command, and the run
ends in whatever the command makes of it. Without that, a scheduler's timeout
would end the wrapper alone: the command would carry on with nobody watching, and
the record would hold a START with no end.
"""

from __future__ import annotations

import argparse
import os
import signal
import subprocess
import sys
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from types import FrameType

from openlineage.client.event_v2 import RunState

from . import __version__
from .emit import Declaration, NotSent, emit

#: What a scheduler, a terminal and a closing session send to end a process.
#: Looked up by name because Windows has no SIGHUP.
STOP_SIGNALS = [
    getattr(signal, name) for name in ("SIGTERM", "SIGINT", "SIGHUP") if hasattr(signal, name)
]


class CommandFailed(Exception):
    """A non-zero exit, carried into the FAIL event as its message."""


def _in_terminal_foreground() -> bool:
    """Whether Ctrl-C reaches the command without the wrapper's help.

    A terminal sends SIGINT to the whole foreground process group, the command
    included. Passing it on as well would deliver it twice, and many programs take
    a second Ctrl-C to mean *stop without cleaning up*. Windows consoles behave the
    same way.
    """
    if os.name == "nt":
        return True
    try:
        terminal = os.open("/dev/tty", os.O_RDONLY | os.O_NOCTTY)
    except OSError:
        return False
    try:
        return os.tcgetpgrp(terminal) == os.getpgrp()
    except OSError:
        return False
    finally:
        os.close(terminal)


@contextmanager
def _passing_signals_on(process: subprocess.Popen[bytes]) -> Generator[None]:
    """Hand a stop signal to the command, and keep waiting for it to end.

    A signal the caller already ignores is left alone, which is how `nohup` works
    and how a shell starts a background job.
    """

    def pass_on(number: int, _frame: FrameType | None) -> None:
        if number == signal.SIGINT and _in_terminal_foreground():
            return
        process.send_signal(number)

    previous = {}
    for number in STOP_SIGNALS:
        if signal.getsignal(number) is not signal.SIG_IGN:
            previous[number] = signal.signal(number, pass_on)
    try:
        yield
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)


def _run(command: Sequence[str]) -> tuple[int, str]:
    """The exit status to forward, and how the command ended if it was not well."""
    # Running whatever the caller named is the point, as an argument list and
    # never through a shell.
    process = subprocess.Popen(command)
    with _passing_signals_on(process):
        status = process.wait()
    if status < 0:
        # Popen reports death by signal N as -N; a shell, and every scheduler
        # that reads one, reports 128 + N.
        try:
            name = signal.Signals(-status).name
        except ValueError:
            name = f"signal {-status}"
        return 128 - status, f"{command[0]} was ended by {name}"
    return status, f"{command[0]} exited {status}" if status else ""


def _classify(pairs: Sequence[str]) -> dict[str, dict[str, str]]:
    """`dataset:key=value` into `{dataset: {key: value}}`.

    Repeated for each tag rather than a single JSON blob, so a value with a
    comma or a space in it needs no quoting rules of our own.

    The dataset is taken up to the *last* colon and the value from the *first*
    equals sign, because a dataset key is often a URI — `s3://acme-exports/…` —
    and a tag key is never either.
    """
    out: dict[str, dict[str, str]] = {}
    for pair in pairs:
        left, equals, value = pair.partition("=")
        dataset, sep, key = left.rpartition(":")
        if not (sep and equals and dataset and key and value):
            raise SystemExit(
                f"--tag {pair!r} should be `dataset:key=value`, for example "
                "`warehouse/crm_raw.contacts:data_category=contact`"
            )
        out.setdefault(dataset, {})[key] = value
    return out


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="art30-emit",
        description="Run a command and emit the OpenLineage Art. 30 processing facet around it.",
        epilog=(
            "Where the events go is the OpenLineage client's decision: set OPENLINEAGE_URL "
            "or OPENLINEAGE_CONFIG. With neither, set ART30_EMIT_FILE to append them to a "
            "file, which is enough to read what a first run produced."
        ),
    )
    parser.add_argument("--version", action="version", version=f"art30-emit {__version__}")
    parser.add_argument(
        "--job",
        required=True,
        metavar="NAMESPACE/NAME",
        help="what ran, for example acme.crm/consent-sync",
    )
    parser.add_argument(
        "--purpose",
        default="",
        help="Art. 30(1)(b), the purpose of the processing; omitted if not given",
    )
    parser.add_argument(
        "--legal-basis",
        default="",
        help="the lawful basis under Art. 6(1); omitted if not given",
    )
    parser.add_argument(
        "--reads",
        action="append",
        default=[],
        metavar="NAMESPACE/NAME",
        help="an input dataset; repeat for several",
    )
    parser.add_argument(
        "--writes",
        action="append",
        default=[],
        metavar="NAMESPACE/NAME",
        help="an output dataset; repeat for several",
    )
    parser.add_argument(
        "--tag",
        action="append",
        default=[],
        metavar="DATASET:KEY=VALUE",
        help=(
            "a classification for one of those datasets, emitted as the standard tags "
            "facet; repeat for several"
        ),
    )
    parser.add_argument(
        "--run-id",
        default="",
        help="reuse an existing run id instead of generating one",
    )
    parser.add_argument(
        "--repository",
        default="",
        metavar="URL",
        help=(
            "where the code lives, as the standard sourceCodeLocation job facet's "
            "repoUrl; falls back to ART30_EMIT_REPOSITORY"
        ),
    )
    parser.add_argument(
        "--commit",
        default="",
        metavar="SHA",
        help=(
            "the version that ran, as sourceCodeLocation's version; falls back to ART30_EMIT_COMMIT"
        ),
    )
    parser.add_argument(
        "--branch",
        default="",
        help="sourceCodeLocation's branch, optional; falls back to ART30_EMIT_BRANCH",
    )
    parser.add_argument(
        "--path",
        default="",
        help=(
            "where in the repository, optional, as sourceCodeLocation's path; falls "
            "back to ART30_EMIT_PATH"
        ),
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help=(
            "do not run the command if its START event cannot be sent, and exit non-zero "
            "if COMPLETE cannot; without it both are a warning. Also ART30_EMIT_STRICT=1"
        ),
    )
    parser.add_argument(
        "command",
        nargs=argparse.REMAINDER,
        help="-- followed by the command to run",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)

    command = list(args.command)
    if command and command[0] == "--":
        command = command[1:]
    if not command:
        raise SystemExit("nothing to run: put the command after --")

    declaration = Declaration(
        job=args.job,
        purpose=args.purpose,
        legal_basis=args.legal_basis,
        reads=tuple(args.reads),
        writes=tuple(args.writes),
        classify=_classify(args.tag),
        run_id=args.run_id,
        repository=args.repository,
        commit=args.commit,
        branch=args.branch,
        path=args.path,
        strict=args.strict,
    )

    try:
        emit(declaration, RunState.START)
        try:
            status, problem = _run(command)
        except OSError as error:
            emit(declaration, RunState.FAIL, error=error)
            raise SystemExit(f"{command[0]}: {error}") from error

        if status:
            emit(declaration, RunState.FAIL, error=CommandFailed(problem))
        else:
            emit(declaration, RunState.COMPLETE)
    except NotSent as error:
        raise SystemExit(f"art30-emit: {error}") from error
    return status


if __name__ == "__main__":
    sys.exit(main())
