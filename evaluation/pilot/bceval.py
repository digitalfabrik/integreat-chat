"""bceval - single command-line entry point of the Bescheid-Check evaluation (#518).

A thin dispatcher over the existing modules; every command runs the same code
as the module's own command line (``dataset_spec``, ``eval_runner``,
``evaluate``, ``eval_review``/``eval_store``, ``eval_report``), so saved
artifacts stay compatible. Run from the project root:

    python evaluation/pilot/bceval.py <command> ...    (--help on any command)

Commands:
  dataset validate|describe|lock   dataset description and validation
  run                              plan (--dry-run) or execute a component run:
                                   classifier, extractor, ocr, end_to_end
  resume, status                   recover an interrupted run; completeness
  evaluate extraction|classification|ocr|e2e-summary|metrics
                                   evaluate saved responses (no requests)
  review init|queue|apply          assessment store, review queue, decisions
  rescore                          re-apply the store to saved results
  compare                          compare two result sets
  report                           private or shareable report

Exit codes: see ``EXIT_CODES``.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import sys
from collections.abc import Callable
from pathlib import Path

PILOT = Path(__file__).resolve().parent
if str(PILOT) not in sys.path:
    sys.path.insert(0, str(PILOT))

EXIT_OK, EXIT_FAILED, EXIT_USAGE, EXIT_INCOMPLETE = 0, 1, 2, 3
PROG = "bceval.py"


def _dataset(argv: list[str]) -> int:
    import dataset_spec
    return dataset_spec.main(argv)


def _runner(argv: list[str]) -> int:
    import eval_runner
    code = eval_runner.main(argv)
    return EXIT_INCOMPLETE if code == 2 else code  # runner: 2 = run incomplete


def _evaluate(argv: list[str]) -> int:
    import evaluate
    code = evaluate.main(argv)
    return EXIT_FAILED if code else EXIT_OK  # compare: 2 = refused


def _report(argv: list[str]) -> int:
    import eval_report
    return eval_report.main(argv)


def _review_init(argv: list[str]) -> int:
    import dataset_spec
    import eval_store as es
    import evaluate
    p = argparse.ArgumentParser(
        prog=f"{PROG} review init",
        description="Create the assessment store named by the evaluation config "
                    "('store', relative to the dataset root). Idempotent.")
    p.add_argument("--dataset", type=Path, required=True)
    p.add_argument("--config", type=Path, required=True)
    p.add_argument("--description", default="")
    args = p.parse_args(argv)
    config = evaluate.load_config(args.config)
    if not config.get("store"):
        p.error("the config names no assessment store ('store')")
    dataset = dataset_spec.load(args.dataset)
    store = es.AssessmentStore.create(dataset.root / config["store"], dataset.dataset_id,
                                      args.description)
    print(json.dumps({"store": config["store"], **store.summary()}, ensure_ascii=False,
                     sort_keys=True))
    return EXIT_OK


# name -> (handler, argv prefix for the module, help)
COMMANDS: dict[str, tuple[Callable[[list[str]], int], list[str], str]] = {
    "dataset": (_dataset, [], ("dataset description and validation (validate, describe, "
                              "lock)")),
    "run": (_runner, ["run"], "plan (--dry-run) or execute a component run"),
    "resume": (_runner, ["resume"], "resume an interrupted run"),
    "status": (_runner, ["status"], "completeness of a run (no execution)"),
    "evaluate": (_evaluate, [], ("evaluate saved responses: extraction, classification, "
                                "ocr, e2e-summary, metrics")),
    "review": (None, [], ("semantic review: init (store), queue, apply (decisions), "
                          "confirmations / confirm (owner confirmation of imported "
                          "decisions)")),
    "rescore": (_evaluate, ["rescore"], "re-apply the assessment store (no requests)"),
    "compare": (_evaluate, ["compare"], "compare two result sets"),
    "report": (_report, [], "generate a private or shareable report"),
}
EVALUATE_SUBCOMMANDS = ("extraction", "classification", "ocr", "e2e-summary", "metrics")
REVIEW_SUBCOMMANDS = {"init": (_review_init, []),
                      "queue": (_evaluate, ["review-queue"]),
                      "apply": (_evaluate, ["review-apply"]),
                      "confirmations": (_evaluate, ["review-confirmations"]),
                      "confirm": (_evaluate, ["review-confirm"])}


def known_errors() -> tuple[type[BaseException], ...]:
    """Expected failures: reported as one line, exit code 1."""
    import dataset_spec
    import eval_offline
    import eval_report
    import eval_store
    errors: list[type[BaseException]] = [OSError, ValueError, dataset_spec.DatasetError,
                                         eval_report.ReportError, eval_store.AssessmentError,
                                         eval_offline.OfflineScriptError]
    return tuple(errors)


@contextlib.contextmanager
def _prog(name: str):
    """Usage lines of the delegated parsers read ``bceval.py <command> ...``."""
    old = sys.argv[0]
    sys.argv[0] = name
    try:
        yield
    finally:
        sys.argv[0] = old


EXIT_CODES = """exit codes:
  0  success
  1  operation failed or refused (invalid input, validation errors, refused
     comparison, resume or report, review rows with errors)
  2  invalid command line
  3  run or resume finished with incomplete slots (resume possible)"""


def _usage() -> str:
    lines = [f"usage: {PROG} [--debug] <command> [arguments]", "",
             "Bescheid-Check evaluation (#518); run from the project root.", "",
             "commands:"]
    lines += [f"  {name:<9} {help_}" for name, (_, _, help_) in COMMANDS.items()]
    lines += ["", f"'{PROG} <command> --help' shows the options of a command;",
              "--debug shows the traceback of an error.", "", EXIT_CODES,
              "", "Documentation: evaluation/README.md"]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    debug = "--debug" in argv[:1]
    if debug:
        argv = argv[1:]
    if not argv or argv[0] in ("-h", "--help"):
        print(_usage())
        return EXIT_OK if argv else EXIT_USAGE
    command, rest = argv[0], argv[1:]
    if command not in COMMANDS:
        print(f"{PROG}: unknown command {command!r}\n\n{_usage()}", file=sys.stderr)
        return EXIT_USAGE
    handler, prefix, _ = COMMANDS[command]
    if command == "review":
        if not rest or rest[0] not in REVIEW_SUBCOMMANDS:
            help_ = rest[:1] in (["-h"], ["--help"])
            print(f"usage: {PROG} review {{{','.join(REVIEW_SUBCOMMANDS)}}} ...\n"
                  "  init   create the assessment store named by the config\n"
                  "  queue  build the review queue (queue.json, queue.md, decisions.csv)\n"
                  "  apply  import filled-in decisions into the store",
                  file=sys.stdout if help_ else sys.stderr)
            return EXIT_OK if help_ else EXIT_USAGE
        handler, prefix = REVIEW_SUBCOMMANDS[rest[0]]
        name = f"{PROG} review {rest[0]}" if not prefix else f"{PROG} review"
        rest = rest[1:]
    # Usage lines: the delegated parser adds its own sub-command name.
    else:
        name = PROG if prefix else f"{PROG} {command}"
    if command == "evaluate" and rest and rest[0] not in (*EVALUATE_SUBCOMMANDS, "-h",
                                                            "--help"):
        print(f"{PROG} evaluate: choose one of {', '.join(EVALUATE_SUBCOMMANDS)}",
              file=sys.stderr)
        return EXIT_USAGE
    try:
        with _prog(name):
            return handler(prefix + rest)
    except SystemExit as exc:  # argparse: --help (0) or invalid arguments (2)
        code = 0 if exc.code is None else exc.code if isinstance(exc.code, int) \
            else EXIT_FAILED
        return EXIT_USAGE if code == 2 else code
    except known_errors() as exc:
        if debug:
            raise
        print(f"{PROG} {command}: error: {exc}", file=sys.stderr)
        return EXIT_FAILED


if __name__ == "__main__":
    raise SystemExit(main())
