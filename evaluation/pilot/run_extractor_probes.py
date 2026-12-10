"""Synthetic Extractor regression probes (#518, Extractor v2).

Runs the production ``extract_structured_data`` on the invented texts in
``extractor_probes.json`` and evaluates simple behavioural checks. This is an
experimental check of model behaviour (it calls the LLM), not a quality
metric and not a substitute for the B1 evaluation against approved
references. ``--dry-run`` validates the probe file without model calls.

Results: ``<dataset>/runs/extractor_probes/<stamp>/results.json`` with the
production fingerprint (prompt, schema, commit, diff hash, model).
"""

import argparse
import asyncio
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

import run_extractor as rx

PROBES = rx.PILOT / "extractor_probes.json"
OPS = {"equals", "is_null", "not_null", "is_true", "is_false", "is_empty", "contains",
       "not_contains", "any_item_contains", "no_item_contains",
       "any_item_contains_all", "term_only_qualified"}


def _text(value) -> str:
    if isinstance(value, list):
        return " | ".join(str(v) for v in value)
    return "" if value is None else str(value)


def check(extracted: dict, rule: dict) -> bool:
    """Evaluate one probe rule; text comparisons ignore case."""
    value, op, arg = extracted.get(rule["field"]), rule["op"], rule.get("value")
    low = _text(value).casefold()
    items = [str(v).casefold() for v in value] if isinstance(value, list) else []
    if op == "equals":
        return value == arg
    if op == "is_null":
        return value is None
    if op == "not_null":
        return value is not None
    if op == "is_true":
        return value is True
    if op == "is_false":
        return value is False
    if op == "is_empty":
        return value in (None, [], "")
    if op == "contains":
        return arg.casefold() in low
    if op == "not_contains":
        return arg.casefold() not in low
    if op == "any_item_contains":
        return any(arg.casefold() in item for item in items)
    if op == "no_item_contains":
        return not any(arg.casefold() in item for item in items)
    if op == "any_item_contains_all":
        return any(all(a.casefold() in item for a in arg) for item in items)
    if op == "term_only_qualified":  # term absent, or present with a qualifier
        return arg["term"].casefold() not in low or any(
            q.casefold() in low for q in arg["qualifiers"])
    raise ValueError(f"Unknown check operation: {op}")


def load_probes(known_types: frozenset | None = None,
                extra_files: tuple[Path, ...] = ()) -> list[dict]:
    """Base probes from ``extractor_probes.json`` plus optional additional files.

    The base file is never modified; additions are appended after it.
    """
    probes = json.loads(PROBES.read_text(encoding="utf-8"))["probes"]
    for path in extra_files:
        probes = probes + json.loads(Path(path).read_text(encoding="utf-8"))["probes"]
    ids = [p["id"] for p in probes]
    if len(ids) != len(set(ids)):
        raise ValueError("Duplicate probe IDs")
    for probe in probes:
        if not probe["text"].strip() or not probe["checks"]:
            raise ValueError(f"{probe['id']}: empty text or no checks")
        if known_types is not None and probe["type"] not in known_types:
            raise ValueError(f"{probe['id']}: unknown type {probe['type']!r}")
        for rule in probe["checks"]:
            if rule["op"] not in OPS:
                raise ValueError(f"{probe['id']}: unknown op {rule['op']!r}")
    return probes


def run(extractor: rx.Extractor, repetitions: int, out_root: Path, log=print,
        extra_files: tuple[Path, ...] = ()) -> Path:
    probes = load_probes(extractor.known_types, extra_files)
    out = out_root / datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    out.mkdir(parents=True)
    results = []
    for probe in probes:
        for repetition in range(1, repetitions + 1):
            extractor.take_raw()
            try:
                extracted = asyncio.run(extractor.extract(
                    document_text=probe["text"], bescheid_type=probe["type"],
                    model=extractor.model))
                error = None
            except Exception as exc:  # noqa: BLE001 - recorded, never dropped
                extracted, error = {}, f"{type(exc).__name__}: {exc}"
            raw_reply = extractor.take_raw()
            checks = [{**rule, "passed": bool(extracted) and check(extracted, rule)}
                      for rule in probe["checks"]]
            results.append({"probe": probe["id"], "covers": probe["covers"],
                            "repetition": repetition, "error": error,
                            "passed": bool(extracted) and all(c["passed"] for c in checks),
                            "checks": checks, "extracted": extracted,
                            "raw_response": raw_reply})
            log(f"{probe['id']} rep {repetition}: "
                  f"{'PASS' if results[-1]['passed'] else 'FAIL'}{' ' + error if error else ''}")
    rx.write_json(out / "results.json", {
        "experiment": "extractor_probes", "probe_file_sha256": rx.sha256(
            PROBES.read_text(encoding="utf-8")),
        **({"extra_probe_files": [
            {"file": Path(p).name, "sha256": rx.sha256(Path(p).read_text(encoding="utf-8"))}
            for p in extra_files]} if extra_files else {}),
        "probe_count": len(probes),
        "model": extractor.model, **extractor.fingerprint,
        "repetitions": repetitions, "results": results})
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repetitions", type=int, default=3)
    parser.add_argument("--dataset", type=Path, default=rx.DEFAULT_DATASET)
    parser.add_argument("--extra-probes", type=Path, action="append", default=[],
                        help="Additional probe file appended to extractor_probes.json")
    parser.add_argument("--dry-run", action="store_true",
                        help="Validate the probe file only (no model calls)")
    args = parser.parse_args()
    os.umask(0o077)
    extractor = rx.production_extractor(None)
    if args.dry_run:
        probes = load_probes(extractor.known_types, tuple(args.extra_probes))
        print(f"{len(probes)} probes valid; planned calls: {len(probes) * args.repetitions}")
        print("Fingerprint:", {k: str(v)[:12] for k, v in extractor.fingerprint.items()})
        return 0
    out = run(extractor, args.repetitions, args.dataset.resolve() / "runs" / "extractor_probes",
              extra_files=tuple(args.extra_probes))
    print("Results:", out / "results.json")
    return 0


if __name__ == "__main__":
    sys.exit(main())
