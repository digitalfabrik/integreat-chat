#!/usr/bin/env python3
"""Start the Bescheid-Check evaluation CLI on this checkout (issue #518).

The evaluation lives in its own repository (bescheidcheck-evaluation) and is
not a dependency of integreat-chat. This launcher only finds that repository
and runs its ``evaluation/pilot/bceval.py`` with this checkout as the
production code::

    python tools/bceval.py [--evaluation-dir PATH] <bceval command> [arguments]

All ``bceval`` commands are available (``python tools/bceval.py --help``).
The evaluation repository is ``--evaluation-dir PATH``, else
``$BCEVAL_EVALUATION_DIR``, else ``../bescheidcheck-evaluation`` next to this
checkout. The arguments are passed on unchanged and the process is replaced by
``bceval`` (same Python interpreter, same working directory), so its output,
exit code and signals are those of ``bceval`` itself: paths on the command
line are relative to the current directory, paths inside evaluation
configuration files relative to the evaluation repository.
"""

from __future__ import annotations

import itertools
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ENV = "BCEVAL_EVALUATION_DIR"
DEFAULT = ROOT.parent / "bescheidcheck-evaluation"
CLI = Path("evaluation") / "pilot" / "bceval.py"
PROG = "tools/bceval.py"
EXIT_FAILED, EXIT_USAGE = 1, 2


class LauncherError(Exception):
    def __init__(self, message: str, code: int):
        super().__init__(message)
        self.code = code


def split_arguments(argv: list[str]) -> tuple[str | None, list[str]]:
    """Leading ``--evaluation-dir PATH``; everything else belongs to ``bceval``."""
    if argv[:1] == ["--evaluation-dir"]:
        if len(argv) < 2 or not argv[1]:
            raise LauncherError("--evaluation-dir requires a path", EXIT_USAGE)
        return argv[1], argv[2:]
    if argv and argv[0].startswith("--evaluation-dir="):
        value = argv[0].split("=", 1)[1]
        if not value:
            raise LauncherError("--evaluation-dir requires a path", EXIT_USAGE)
        return value, argv[1:]
    return None, argv


def evaluation_cli(explicit: str | None) -> Path:
    if explicit is not None:
        source, folder = "--evaluation-dir", Path(explicit)
    elif os.environ.get(ENV):
        source, folder = ENV, Path(os.environ[ENV])
    else:
        source, folder = "default", DEFAULT
    cli = Path(os.path.abspath(os.path.expanduser(folder))) / CLI
    if not cli.is_file():
        raise LauncherError(
            f"bescheidcheck-evaluation not found ({source}: {folder}; no {CLI.as_posix()}). "
            f"Clone it next to this checkout, or pass --evaluation-dir PATH or set {ENV}.",
            EXIT_FAILED)
    return cli


def command(argv: list[str]) -> list[str]:
    """The ``bceval`` command line for ``argv`` (launcher arguments removed)."""
    explicit, rest = split_arguments(argv)
    leading = itertools.takewhile(lambda a: a.startswith("-"), rest)  # bceval's global options
    if any(a == "--integreat-chat" or a.startswith("--integreat-chat=") for a in leading):
        raise LauncherError("--integreat-chat is set by the launcher (this checkout); "
                            "run bceval.py directly to select another checkout", EXIT_USAGE)
    return [sys.executable, str(evaluation_cli(explicit)), "--integreat-chat", str(ROOT),
            *rest]


def main(argv: list[str] | None = None) -> int:
    try:
        cmd = command(list(sys.argv[1:] if argv is None else argv))
    except LauncherError as exc:
        print(f"{PROG}: {exc}", file=sys.stderr)
        return exc.code
    sys.stdout.flush()
    sys.stderr.flush()
    os.execv(cmd[0], cmd)  # does not return
    return EXIT_FAILED  # pragma: no cover


if __name__ == "__main__":
    raise SystemExit(main())
