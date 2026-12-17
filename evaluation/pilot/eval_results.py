"""Common, versioned result format for evaluation records (#518, stage S3).

One *envelope* per evaluation run and component::

    {"format": "bescheidcheck-evaluation-results", "format_version": 1,
     "component": "classification" | "extraction" | "ocr",
     "run_id": "<component>-<sha12>",            # deterministic, see run_id()
     "dataset": {dataset_id, version, reference_version,
                 dataset_fingerprint, reference_fingerprint},
     "configuration": {...}, "configuration_fingerprint": "<sha256>",
     "sources": {...},                           # batches / folders read
     "records": [<record>, ...]}

A *record* is one scored unit: a (document, repetition) slot for
classification, a (document, repetition, field) slot for extraction, a page or
an item (checkbox, critical item) for OCR. Four questions are kept apart:

``execution_status``  did the component produce a usable output?
                      ``success`` | ``invalid_output`` | ``technical_failure`` |
                      ``not_run``
``eligibility``       may the unit be scored at all?
                      ``eligible`` | ``excluded`` (reference part outside the
                      scored scope) | ``unannotated`` (no reference value) |
                      ``unresolved_reference`` | ``not_in_cohort`` |
                      ``no_reference``
``outcome``           the *approved or deterministic* result, ``None`` while a
                      semantic decision is missing (``outcome_basis`` says why)
``assessment``        status of a human/AI assessment: ``none`` | ``approved``
                      | ``pending``; a pending proposal is kept in
                      ``assessment.proposed_outcome`` and never becomes the
                      outcome.

Overrides (e.g. a documented semantic correction) are a named *layer*: they
never change the stored records; ``apply_layer`` returns modified copies.
Raw model responses are not copied; ``result_ref``/``input_ref`` point to them.
"""

from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path

import score_corrections as sc

FORMAT = "bescheidcheck-evaluation-results"
FORMAT_VERSION = 1
COMPONENTS = ("classification", "extraction", "ocr")
EXECUTION = ("success", "invalid_output", "technical_failure", "not_run")
ELIGIBILITY = ("eligible", "excluded", "unannotated", "unresolved_reference",
               "not_in_cohort", "no_reference")
ASSESSMENT = ("none", "approved", "pending")
OUTCOMES = {
    "classification": ("correct", "incorrect"),
    "extraction": ("correct", "partial", "missing", "incorrect", "extra"),
    "ocr": ("scored", "exact", "corrupted", "missing", "context_not_recognised",
            "recoverable", "not_recoverable"),
}
BASIS = ("automatic", "value_review", "approved_assessment", "pending_assessment",
         "unresolved", "not_scored")
RECORD_KEYS = ("record_id", "component", "document_id", "repetition", "unit",
               "expected", "actual", "expected_normalized", "actual_normalized",
               "execution_status", "eligibility", "exclusion_reason",
               "automatic_outcome", "outcome", "outcome_basis", "assessment",
               "error", "input_ref", "result_ref", "details")


class ResultFormatError(ValueError):
    pass


def canonical(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def fingerprint(value: object) -> str:
    return hashlib.sha256(canonical(value).encode("utf-8")).hexdigest()


def no_assessment() -> dict:
    return {"status": "none", "source": None, "proposed_outcome": None, "provenance": {}}


def record(component: str, document_id: str, repetition: int | None, unit: dict,
           **values: object) -> dict:
    """Build a record with every key present (missing values are ``None``)."""
    rec = dict.fromkeys(RECORD_KEYS)
    rec.update(component=component, document_id=document_id, repetition=repetition,
               unit=dict(unit), assessment=no_assessment(), details={})
    unknown = set(values) - set(RECORD_KEYS)
    if unknown:
        raise ResultFormatError(f"unknown record keys: {sorted(unknown)}")
    rec.update(values)
    rec["record_id"] = record_id(component, document_id, repetition, unit)
    return rec


def record_id(component: str, document_id: str, repetition: int | None, unit: dict) -> str:
    parts = [component, document_id, f"r{repetition}" if repetition is not None else "-"]
    parts += [f"{k}={unit[k]}" for k in sorted(unit)]
    return "/".join(parts)


def run_id(component: str, dataset_fp: str, configuration_fp: str, sources: dict) -> str:
    """Deterministic: identical inputs give the same run ID (no timestamps)."""
    return f"{component}-{fingerprint([dataset_fp, configuration_fp, sources])[:12]}"


def envelope(component: str, dataset: dict, configuration: dict, sources: dict,
             records: list[dict]) -> dict:
    ds = {k: dataset[k] for k in ("dataset_id", "version", "reference_version",
                                  "dataset_fingerprint", "reference_fingerprint")}
    cfg_fp = fingerprint(configuration)
    env = {"format": FORMAT, "format_version": FORMAT_VERSION, "component": component,
           "run_id": run_id(component, ds["dataset_fingerprint"], cfg_fp, sources),
           "dataset": ds, "configuration": configuration,
           "configuration_fingerprint": cfg_fp, "sources": sources,
           "records": records}
    validate(env)
    return env


def validate(env: dict) -> None:
    """Raise ``ResultFormatError`` on a structurally invalid envelope."""
    if env.get("format") != FORMAT or env.get("format_version") != FORMAT_VERSION:
        raise ResultFormatError("not a version-1 evaluation result envelope")
    comp = env.get("component")
    if comp not in COMPONENTS:
        raise ResultFormatError(f"unknown component {comp!r}")
    if env["configuration_fingerprint"] != fingerprint(env["configuration"]):
        raise ResultFormatError("configuration fingerprint does not match")
    seen = set()
    for rec in env["records"]:
        missing = [k for k in RECORD_KEYS if k not in rec]
        if missing:
            raise ResultFormatError(f"{rec.get('record_id')}: missing keys {missing}")
        if rec["record_id"] in seen:
            raise ResultFormatError(f"duplicate record {rec['record_id']}")
        seen.add(rec["record_id"])
        if rec["component"] != comp:
            raise ResultFormatError(f"{rec['record_id']}: component mismatch")
        checks = (("execution_status", EXECUTION), ("eligibility", ELIGIBILITY),
                  ("outcome_basis", BASIS))
        for key, allowed in checks:
            if rec[key] not in allowed:
                raise ResultFormatError(f"{rec['record_id']}: {key}={rec[key]!r}")
        if rec["assessment"]["status"] not in ASSESSMENT:
            raise ResultFormatError(f"{rec['record_id']}: assessment status")
        for key in ("outcome", "automatic_outcome"):
            if rec[key] is not None and rec[key] not in OUTCOMES[comp]:
                raise ResultFormatError(f"{rec['record_id']}: {key}={rec[key]!r}")
        proposed = rec["assessment"].get("proposed_outcome")
        if proposed is not None and proposed not in OUTCOMES[comp]:
            raise ResultFormatError(f"{rec['record_id']}: proposed outcome {proposed!r}")
        scored = rec["eligibility"] == "eligible" and rec["execution_status"] in (
            "success", "invalid_output")
        if rec["outcome"] is not None and not scored:
            raise ResultFormatError(f"{rec['record_id']}: outcome on an unscored unit")
        if rec["assessment"]["status"] == "pending" and rec["outcome"] is not None:
            raise ResultFormatError(f"{rec['record_id']}: pending assessment with an outcome")


# --------------------------------------------------------------------------
# Additive metadata (regression comparisons)
# --------------------------------------------------------------------------

# Record keys that later stages add to format-v1 records *without* changing
# any value, decision or outcome. A regression comparison of a new
# reproduction with a protected historical output may drop exactly these keys,
# and only where the historical record does not have them (a key present on
# both sides must be equal). Everything else must stay identical.
ADDITIVE_RECORD_KEYS = {
    "S6": {
        "classification": {"input_ref": ("input_variant", "path", "sha256",
                                         "model_input_sha256")},
        "extraction": {"input_ref": ("input_variant",)},
        "ocr": {"input_ref": ("reference_sha256", "input_sha256"),
                "details": ("reference_quality",)},
    },
}


def strip_additive(new: dict, old: dict, stages: tuple[str, ...] = ("S6",),
                   counts: dict | None = None) -> dict:
    """Copy of ``new`` without the additive keys that ``old`` does not have.

    ``counts`` (optional) receives ``"<stage>:<component>.<block>.<key>"`` ->
    number of removed keys, so a report can state exactly what was dropped.
    """
    out = copy.deepcopy(new)
    for stage in stages:
        for block, keys in ADDITIVE_RECORD_KEYS[stage].get(new["component"], {}).items():
            target = out.get(block)
            if not isinstance(target, dict):
                continue
            had = old.get(block) if isinstance(old.get(block), dict) else {}
            for key in keys:
                if key in target and key not in had:
                    del target[key]
                    if counts is not None:
                        name = f"{stage}:{new['component']}.{block}.{key}"
                        counts[name] = counts.get(name, 0) + 1
    return out


def write(env: dict, path: Path) -> None:
    validate(env)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(env, ensure_ascii=False, indent=1, sort_keys=True) + "\n",
                    encoding="utf-8")


def read(path: Path) -> dict:
    env = json.loads(path.read_text(encoding="utf-8"))
    validate(env)
    return env


# --------------------------------------------------------------------------
# Layers
# --------------------------------------------------------------------------

def apply_layer(records: list[dict], name: str, overrides: list[dict],
                require_match: bool = True) -> list[dict]:
    """Return copies with approved manual score corrections applied (records unchanged).

    Each override: {"match": {record key or unit key: value, ...},
    "from": outcome or None (any), "to": outcome, "reason": text,
    "assessment": approved assessment with provenance} (``score_corrections``).
    An override without an approved assessment raises
    ``score_corrections.CorrectionError``. With ``require_match`` an override
    that matches no record raises (it would otherwise silently do nothing).
    """
    out = copy.deepcopy(records)
    sc.validate_all(overrides, f"layer {name!r}")
    for ov in overrides:
        hits = 0
        for rec in out:
            flat = {**rec, **rec["unit"]}
            if all(flat.get(k) == v for k, v in ov["match"].items()) and (
                    ov.get("from") is None or rec["outcome"] == ov["from"]):
                rec["details"].setdefault("layers", []).append(
                    {"layer": name, "from": rec["outcome"], "to": ov["to"],
                     "reason": ov["reason"], "assessment": sc.provenance(ov)})
                rec["outcome"] = ov["to"]
                hits += 1
        if require_match and not hits:
            raise ResultFormatError(f"layer {name}: override matches nothing: {ov['match']}")
    return out
