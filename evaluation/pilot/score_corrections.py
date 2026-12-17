"""Manual score corrections: approved assessments with recorded provenance only.

A manual score correction replaces an automatic or reviewed outcome, for
example in a separately reported layer. It is accepted only when it carries an
explicit, approved assessment::

    {"match": {"document_id": "D1", "field": "authority"},
     "from": "incorrect",                       # optional: only this outcome
     "to": "correct",
     "reason": "why the outcome is wrong",
     "assessment": {"status": "approved",
                    "reviewer": {"id": "<person>", "role": "<human role>"},
                    "approved_at": "2026-12-15",
                    "source": "<where the decision is recorded>"}}

The reviewer must be a person: roles in ``NON_HUMAN_ROLES`` are refused, the
same rule as in the assessment store. Pending, rejected or incomplete
assessments are refused with an error, never applied silently. Corrections
are data of a dataset or an evaluation configuration; no document identifier
belongs in the evaluation code.

Correction files (``--corrections``) have the format::

    {"format": "bescheidcheck-score-corrections", "version": 1,
     "corrections": [<correction>, ...]}
"""

from __future__ import annotations

import json
import re
from pathlib import Path

FORMAT = "bescheidcheck-score-corrections"
VERSION = 1
NON_HUMAN_ROLES = {"ai", "assistant", "model", "llm", "automatic", "system"}
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}([T ][0-9:.+\-Z]*)?$")


class CorrectionError(ValueError):
    """A manual score correction without a valid approved assessment."""


def _text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def validate_approval(a: object, where: str = "approval") -> dict:
    """Return ``a`` if it records an approval by a person, else raise.

    The single check of an approval used by every path that lets a decision
    change a score (inline corrections, store assessments, value reviews,
    layers): status ``approved``, a reviewer with id and a human role, an ISO
    approval date and a source (where the decision is recorded).
    """
    if not isinstance(a, dict):
        raise CorrectionError(f"{where}: no assessment recorded; a manual score "
                              "correction needs an approved assessment")
    if a.get("status") != "approved":
        raise CorrectionError(f"{where}: assessment status {a.get('status')!r}; only "
                              "approved assessments may correct a score")
    reviewer = a.get("reviewer")
    if not (isinstance(reviewer, dict) and _text(reviewer.get("id"))
            and _text(reviewer.get("role"))):
        raise CorrectionError(f"{where}: the approval needs a reviewer id and role")
    if reviewer["role"].strip().casefold() in NON_HUMAN_ROLES:
        raise CorrectionError(f"{where}: approval by a non-human reviewer role "
                              f"{reviewer['role']!r}")
    if not (_text(a.get("approved_at")) and _DATE.match(a["approved_at"].strip())):
        raise CorrectionError(f"{where}: 'approved_at' must be an ISO date")
    if not _text(a.get("source")):
        raise CorrectionError(f"{where}: 'source' (where the approval is recorded) "
                              "is missing")
    return a


def validate(correction: dict, where: str = "correction") -> dict:
    """Return ``correction`` if it is complete and approved, else raise.

    Args:
        correction: one correction (see the module docstring).
        where: label for error messages (layer or file name).
    """
    if not isinstance(correction, dict):
        raise CorrectionError(f"{where}: a correction must be an object")
    match = correction.get("match")
    if not isinstance(match, dict) or not match:
        raise CorrectionError(f"{where}: 'match' must name the corrected unit")
    if not _text(correction.get("to")):
        raise CorrectionError(f"{where} {match}: 'to' (corrected outcome) is missing")
    if not _text(correction.get("reason")):
        raise CorrectionError(f"{where} {match}: 'reason' is missing")
    validate_approval(correction.get("assessment"), f"{where} {match}")
    return correction


def validate_all(corrections: list[dict], where: str = "corrections") -> list[dict]:
    """Validate every correction of a list; raise on the first invalid one."""
    if not isinstance(corrections, list):
        raise CorrectionError(f"{where}: corrections must be a list")
    return [validate(c, where) for c in corrections]


def validate_layers(layers: dict) -> dict:
    """Validate the ``layers`` of an evaluation configuration."""
    if not isinstance(layers, dict):
        raise CorrectionError("layers must map a layer name to a list of corrections")
    return {name: validate_all(items, f"layer {name!r}") for name, items in layers.items()}


def load(path: Path) -> list[dict]:
    """Corrections of a correction file, validated."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if data.get("format") != FORMAT or data.get("version") != VERSION:
        raise CorrectionError(f"{path}: not a {FORMAT} v{VERSION} file")
    return validate_all(data.get("corrections"), str(path))


def matches(correction: dict, unit: dict) -> bool:
    """Whether ``correction`` applies to ``unit`` (all ``match`` keys equal)."""
    return all(str(unit.get(k)) == str(v) for k, v in correction["match"].items())


def corrected(status: str, unit: dict, corrections: list[dict]) -> tuple[str, dict | None]:
    """Status after the first applicable correction and that correction.

    ``corrections`` must already be validated. A correction with ``from``
    applies only to that status.
    """
    for c in corrections:
        if matches(c, unit) and c.get("from") in (None, status):
            return c["to"], c
    return status, None


def provenance(correction: dict) -> dict:
    """The recorded approval of a correction, for result details."""
    a = correction["assessment"]
    return {"status": a["status"], "reviewer": a["reviewer"],
            "approved_at": a["approved_at"], "source": a["source"]}
