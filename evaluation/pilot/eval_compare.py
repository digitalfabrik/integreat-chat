"""Generic comparison of two saved evaluation result sets (#518, stage S5).

No model, OCR or network requests: the inputs are two result envelopes
(``eval_results``) of the same component. Nothing dataset-specific is in this
module; field kinds, labels, documents and units come from the envelopes,
and dataset-specific choices are passed in as ``settings``.

``compare(baseline, candidate, settings)`` returns a versioned,
deterministic comparison artifact:

1. **Compatibility** (``check_compatibility``): every condition of the two
   result sets is classified as

   - *required*: must be equal (result format, component, evaluator, scope,
     cohort, dataset and reference identity, field definitions and matching
     rules, classification taxonomy, semantic rule set, OCR reference kind
     and reliability rules); a difference refuses the comparison;
   - *experimental*: may be the compared variable (model, prompt, schema,
     component version, input and preprocessing, document type source, OCR
     or classifier configuration). A difference is ``intentional`` when the
     variable is declared in ``settings["variables"]``, otherwise
     ``undeclared`` (reported; refused only with ``strict_variables``);
   - *assessment state*: the approval state the outcomes were resolved with
     (store snapshot or assessment files). A difference refuses the paired
     comparison unless ``assessments`` is the declared variable (e.g. the
     same results before and after semantic review) or both sets were
     rescored with one common store snapshot (``evaluate.py compare
     --rescore-config``).

   Different datasets or reference versions are compared only with
   ``settings["mode"] = "matched_subset"``: a unit is then paired only where
   its reference value, evaluation rules and unit are demonstrably equal
   (extraction: reference and rules fingerprints of the slot binding;
   classification: the same reference label in both taxonomies; OCR: only
   critical items with the same expected value and kind). Such a result is
   labelled a matched-subset comparison, never a comparison of the datasets.

2. **Pairing** by stable identifiers: (document, repetition, unit) - i.e.
   document and repetition for classification, document, repetition and
   field for extraction, document and page / item for OCR. Duplicates refuse
   the comparison; unmatched, ineligible, failed, pending and unresolved
   units are counted and kept, never dropped silently.

3. **Metrics** with the S3 metric functions (``eval_extraction.metrics``,
   ``eval_classification.metrics``, ``eval_ocr.metrics``) on the *same*
   units for both sides: ``mutually_resolved`` (both sides have an approved
   or deterministic outcome) for accuracy-type metrics and
   ``common_eligible`` (both eligible) for bounds, coverage and failure
   rates. Each side's own full figures are reported separately as
   ``unpaired`` and are not a paired comparison.

4. **Individual changes**: one entry per paired unit with both outcomes, a
   change category and a transition matrix. Outcome order (better / worse)
   is ``DEFAULT_RANK`` or ``settings["outcome_rank"]``. Pending and
   unresolved outcomes are never treated as correct or incorrect. Causes are
   never inferred: ``settings["annotations"]`` may attach documented causes,
   kept apart as ``verified_causes`` and ``hypotheses``.

5. **Statistics**: paired document-level bootstrap
   (``eval_stats.paired_cluster_bootstrap``) of metric differences;
   bounds of the difference for unresolved units.
"""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from pathlib import Path

import eval_classification as ec
import eval_extraction as ex
import eval_ocr as eo
import eval_results as er
import eval_stats as st
import matching

COMPARISON_FORMAT = "bescheidcheck-evaluation-comparison"
COMPARISON_VERSION = 1
MODES = ("paired", "matched_subset")

# Variables a comparison may intentionally vary.
VARIABLES = ("model", "prompt", "schema", "component_version", "component_configuration",
             "input", "document_type_source", "assessments", "environment",
             "experiment_label", "configuration")
# Differences that never affect validity (reported only).
INFORMATIONAL = ("environment", "experiment_label")

# Better outcomes have a lower rank; equal ranks are different errors.
DEFAULT_RANK = {
    "classification": {"correct": 0, "incorrect": 1},
    "extraction": {"correct": 0, "partial": 1, "missing": 2, "incorrect": 2, "extra": 2},
    "ocr": {"exact": 0, "recoverable": 0, "corrupted": 1, "context_not_recognised": 1,
            "not_recoverable": 1, "missing": 2},
}

# Evaluation conditions per component: must be equal for any comparison.
REQUIRED_CONFIG = {
    "classification": ("evaluator", "format_version", "cohort"),
    "extraction": ("evaluator", "format_version", "scope", "cohort"),
    "ocr": ("evaluator", "format_version", "cohort", "reliability_rule",
            "model_char_limit", "critical_fields"),
}
# Configuration blocks that describe the evaluated component (experimental).
COMPONENT_CONFIG = {"classification": "model_configuration",
                    "extraction": "run_configurations", "ocr": "ocr_configuration"}

# Component configuration keys -> variable (generic runner key names; a key
# not listed here is reported as the variable "configuration").
KEY_VARIABLES = (
    ("model", "model"), ("temperature", "model"), ("llm_timeout", "model"),
    ("prompt", "prompt"), ("rendered_prompt", "prompt"), ("schema", "schema"),
    ("commit", "component_version"), ("production_diff", "component_version"),
    ("production_code_dirty", "component_version"), ("file_sha256", "component_version"),
    ("code_sha256", "component_version"), ("max_chars", "input"),
    ("input", "input"), ("document_type_source", "document_type_source"),
    ("allowed_types", "component_configuration"),
    ("taxonomy_context", "component_configuration"),
    ("bescheid_ocr_settings", "component_configuration"),
    ("pipeline", "component_configuration"), ("rapidocr", "component_configuration"),
    ("limits", "component_configuration"), ("upload_gate", "component_configuration"),
    ("hardware", "environment"), ("libraries", "environment"),
    ("experiment", "experiment_label"), ("config_file_note", "configuration"),
)

STATE_ORDER = ("correct", "exact", "recoverable", "scored", "partial", "corrupted",
               "context_not_recognised", "not_recoverable", "missing", "incorrect", "extra",
               "pending", "unresolved", "not_scored", "technical_failure", "not_run",
               "not_eligible", "absent")
RESOLVED_EXCLUDED = ("pending", "unresolved", "not_scored", "technical_failure", "not_run",
                     "not_eligible", "absent")
CATEGORIES = ("improved", "regressed", "changed_error", "unchanged_output_changed",
              "unchanged", "newly_resolved", "newly_unresolved", "unresolved_both",
              "new_technical_failure", "technical_failure_resolved",
              "technical_failure_both", "eligibility_changed", "not_eligible_both",
              "not_scored_both",
              "not_comparable", "only_in_baseline", "only_in_candidate")


class ComparisonError(ValueError):
    pass


# --------------------------------------------------------------------------
# Settings
# --------------------------------------------------------------------------

def normalise_settings(settings: dict | None) -> dict:
    s = dict(settings or {})
    s.setdefault("mode", "paired")
    if s["mode"] not in MODES:
        raise ComparisonError(f"unknown mode {s['mode']!r}")
    unknown = set(s.get("variables", [])) - set(VARIABLES)
    if unknown:
        raise ComparisonError(f"unknown variables {sorted(unknown)}; allowed: {VARIABLES}")
    s["variables"] = sorted(set(s.get("variables", [])))
    s.setdefault("declared", {})
    s.setdefault("strict_variables", False)
    s.setdefault("view", "raw")
    if s["view"] not in ("raw", "effective"):
        raise ComparisonError("view must be raw or effective")
    s.setdefault("provisional", False)
    s.setdefault("annotations", [])
    boot = {"resamples": st.BOOTSTRAP_RESAMPLES, "seed": st.BOOTSTRAP_SEED, "level": 0.95}
    boot.update(s.get("bootstrap", {}))
    s["bootstrap"] = boot
    return s


# --------------------------------------------------------------------------
# Compatibility
# --------------------------------------------------------------------------

def _check(name: str, category: str, verdict: str, baseline: object, candidate: object,
           message: str) -> dict:
    return {"check": name, "category": category, "verdict": verdict, "baseline": baseline,
            "candidate": candidate, "message": message}


def _flatten(value: object, prefix: str = "") -> dict[str, object]:
    if isinstance(value, dict):
        out = {}
        for k in sorted(value):
            out.update(_flatten(value[k], f"{prefix}.{k}" if prefix else str(k)))
        return out
    return {prefix: value}


def _variable(path: str) -> str:
    for part in path.split("."):
        for needle, variable in KEY_VARIABLES:
            if part.startswith(needle):
                return variable
    return "configuration"


def _component_config(env: dict) -> dict[str, object]:
    """Flattened component configuration; a list of run configurations is
    flattened per key into the sorted set of its values."""
    cfg = env["configuration"].get(COMPONENT_CONFIG[env["component"]])
    if isinstance(cfg, list):
        merged: dict[str, set] = defaultdict(set)
        for item in _recorded_run_configurations(cfg):
            for k, v in _flatten(item).items():
                merged[k].add(er.canonical(v))
        return {k: [json.loads(v) for v in sorted(vals)] for k, vals in merged.items()}
    return _flatten(cfg) if cfg is not None else {}


def _recorded_run_configurations(cfg: list) -> list:
    """Run configurations that record at least one value.

    A record whose run folder has no readable ``run.json`` (for example an
    attempt whose files are missing) carries a run configuration with every
    value ``None``. It records no configuration, so it is not a second,
    different configuration of the run; ``missing_run_configurations`` counts it.
    """
    return [item for item in cfg
            if not isinstance(item, dict) or any(v is not None for v in item.values())]


def missing_run_configurations(env: dict) -> int:
    """Number of run-configuration entries without any recorded value."""
    cfg = env["configuration"].get(COMPONENT_CONFIG[env["component"]])
    return len(cfg) - len(_recorded_run_configurations(cfg)) if isinstance(cfg, list) else 0


def execution_modes(env: dict) -> list[str]:
    """``component`` or ``end_to_end`` as recorded by the runners (S6).

    Results of runs that predate S6 record no mode: they are controlled
    component runs.
    """
    value = _component_config(env).get("execution_mode")
    if value is None:
        return ["component"]
    return sorted(set(value)) if isinstance(value, list) else [value]


def _assessment_state(env: dict) -> dict:
    cfg = env["configuration"]
    store = cfg.get("assessment_store")
    if store:
        return {"kind": "store", "log_fingerprint": store.get("log_fingerprint"),
                "value_reviews": store.get("value_reviews"),
                "value_review_rules": store.get("value_review_rules")}
    if env["component"] == "extraction":
        return {"kind": "files", "sources": cfg.get("assessment_sources"),
                "reuse_rule": cfg.get("reuse_rule"), "value_reviews": "dataset"}
    return {"kind": "none"}


def _approval_mode(env: dict) -> str:
    """Approval policy of a result set (``evaluate.approval_policy``); extraction
    results that predate the policy are legacy reproductions."""
    if env["component"] != "extraction":
        return "not_applicable"
    return (env["configuration"].get("approval_policy") or {}).get(
        "mode", "legacy_reproduction")


def _assessment_rules(env: dict) -> object:
    store = env["configuration"].get("assessment_store") or {}
    return store.get("assessment_rules")


def _field_definitions(env: dict) -> dict:
    out: dict[str, set] = defaultdict(set)
    for r in env["records"]:
        if "field" in r["unit"] and r["details"].get("field_type") is not None:
            out[r["unit"]["field"]].add((r["details"]["field_type"], r["details"]["matching"]))
    return {f: sorted(v) for f, v in sorted(out.items())}


def _matching_versions(env: dict) -> list:
    return sorted({(r["details"].get("binding") or {}).get("rules", {}).get(
        "matching_version") for r in env["records"] if r["details"].get("binding")},
        key=str)


def _inputs(env: dict) -> dict[str, list]:
    """Input fingerprints per document as recorded in the records."""
    out: dict[str, set] = defaultdict(set)
    for r in env["records"]:
        sha = (r.get("input_ref") or {}).get("sha256")
        if sha:
            out[r["document_id"]].add(sha)
    return {d: sorted(v) for d, v in out.items()}


def _variants(env: dict) -> dict[str, list]:
    out: dict[str, set] = defaultdict(set)
    for r in env["records"]:
        if r["details"].get("variant") is not None:
            out[r["document_id"]].add(str(r["details"]["variant"]))
    return {d: sorted(v) for d, v in out.items()}


def check_compatibility(baseline: dict, candidate: dict, settings: dict | None = None,
                        taxonomies: tuple | None = None) -> dict:
    """Classify every difference between two result sets (see module doc).

    Returns {"status": "compatible" | "matched_subset" | "incompatible",
    "checks": [...], "incompatibilities": [...], "intentional": [...],
    "undeclared": [...]}.
    """
    s = normalise_settings(settings)
    checks = []
    for env, side in ((baseline, "baseline"), (candidate, "candidate")):
        try:
            er.validate(env)
        except (er.ResultFormatError, KeyError, TypeError) as exc:
            checks.append(_check("result_format", "required", "incompatible", None, None,
                                 f"{side}: not a valid result envelope ({exc})"))
    if checks:
        return _status(checks)

    def required(name: str, a: object, b: object, what: str, subset_ok: bool = False) -> None:
        if a == b:
            checks.append(_check(name, "required", "equal", a, b, f"{what} equal"))
        elif subset_ok and s["mode"] == "matched_subset":
            checks.append(_check(name, "required", "matched_subset", a, b,
                                 f"{what} differ: only units with demonstrably equal "
                                 "reference values, rules and units are paired"))
        else:
            hint = (" (use mode 'matched_subset' to compare only demonstrably equal units)"
                    if subset_ok else "")
            checks.append(_check(name, "required", "incompatible", a, b,
                                 f"{what} differ{hint}"))

    required("result_format", [baseline["format"], baseline["format_version"]],
             [candidate["format"], candidate["format_version"]], "result format and version")
    required("component", baseline["component"], candidate["component"], "components")
    if baseline["component"] != candidate["component"]:
        return _status(checks)
    comp = baseline["component"]
    bcfg, ccfg = baseline["configuration"], candidate["configuration"]
    for key in REQUIRED_CONFIG[comp]:
        required(f"evaluation_mode.{key}", bcfg.get(key), ccfg.get(key), f"evaluation {key}")
    required("execution_mode", execution_modes(baseline), execution_modes(candidate),
             "execution modes (end-to-end runs are never compared with controlled "
             "component runs)")
    bds, cds = baseline["dataset"], candidate["dataset"]
    required("dataset_identity", [bds["dataset_id"], bds["version"], bds["reference_version"]],
             [cds["dataset_id"], cds["version"], cds["reference_version"]],
             "dataset ID, version and reference version", subset_ok=True)
    required("dataset_fingerprints", [bds["dataset_fingerprint"], bds["reference_fingerprint"]],
             [cds["dataset_fingerprint"], cds["reference_fingerprint"]],
             "dataset and reference fingerprints", subset_ok=True)
    if comp == "extraction":
        bf, cf = _field_definitions(baseline), _field_definitions(candidate)
        common = sorted(set(bf) & set(cf))
        required("field_definitions", {f: bf[f] for f in common}, {f: cf[f] for f in common},
                 "field types and matching kinds of the common fields", subset_ok=True)
        required("matching_rules", _matching_versions(baseline), _matching_versions(candidate),
                 "matching rule versions", subset_ok=True)
        required("assessment_rules", _assessment_rules(baseline), _assessment_rules(candidate),
                 "semantic assessment rule sets")
    if comp == "classification":
        if taxonomies is not None:
            tb, tc = sorted(taxonomies[0]), sorted(taxonomies[1])
            required("taxonomy", tb, tc, "classification taxonomies", subset_ok=True)
        elif bds["dataset_fingerprint"] == cds["dataset_fingerprint"]:
            checks.append(_check("taxonomy", "required", "equal", None, None,
                                 "taxonomy not supplied; implied equal by the dataset "
                                 "fingerprint"))
        else:
            checks.append(_check("taxonomy", "required", "incompatible", None, None,
                                 "datasets differ and no taxonomies were supplied"))
    if comp == "ocr":
        kinds = [sorted({r["details"].get("reference_kind") for r in e["records"]
                         if "page" in r["unit"]}, key=str) for e in (baseline, candidate)]
        required("ocr_reference_kind", kinds[0], kinds[1], "OCR reference kinds")

    # Validated results and legacy reproductions are never compared.
    required("approval_policy", _approval_mode(baseline), _approval_mode(candidate),
             "approval policies (validated vs legacy reproduction)")

    # Assessment state (approval state the outcomes were resolved with).
    ab, ac = _assessment_state(baseline), _assessment_state(candidate)
    for side, state in (("baseline", ab), ("candidate", ac)):
        if state.get("value_reviews") in ("store", "dataset"):
            checks.append(_check(f"value_review_binding.{side}", "assessment", "warning",
                                 state["value_reviews"], None,
                                 f"{side}: value reviews applied with the historical "
                                 "matcher binding (no rules/context check)"))
    if ab == ac:
        checks.append(_check("assessment_state", "assessment", "equal", ab, ac,
                             "same assessment state"))
    elif "assessments" in s["variables"]:
        checks.append(_check("assessment_state", "assessment", "intentional", ab, ac,
                             "assessment state differs; declared as the compared variable"))
    else:
        checks.append(_check("assessment_state", "assessment", "incompatible", ab, ac,
                             "assessment states differ: rescore both result sets with one "
                             "common assessment-store snapshot, or declare 'assessments' "
                             "as the compared variable"))

    # Experimental differences.
    for side, env in (("baseline", baseline), ("candidate", candidate)):
        missing = missing_run_configurations(env)
        if missing:
            checks.append(_check(f"run_configuration_records.{side}", "experimental",
                                 "warning", missing, None,
                                 f"{side}: {missing} run-configuration entr"
                                 f"{'y' if missing == 1 else 'ies'} without recorded values "
                                 "(records without a readable run.json) ignored"))
    fb, fc = _component_config(baseline), _component_config(candidate)
    diffs: dict[str, list] = defaultdict(list)
    for path in sorted(set(fb) | set(fc)):
        if path == "execution_mode":
            continue  # a required check (above)
        if fb.get(path) != fc.get(path):
            diffs[_variable(path)].append(path)
    ib, ic = _inputs(baseline), _inputs(candidate)
    changed_inputs = sorted(d for d in set(ib) & set(ic) if ib[d] != ic[d])
    if changed_inputs:
        diffs["input"].append(f"input fingerprints of {len(changed_inputs)} documents")
    vb, vc = _variants(baseline), _variants(candidate)
    changed_variants = sorted(d for d in set(vb) & set(vc) if vb[d] != vc[d])
    if changed_variants:
        diffs["input"].append(f"input variants of {len(changed_variants)} documents")
    for variable, paths in sorted(diffs.items()):
        declared = variable in s["variables"]
        verdict = ("intentional" if declared else "informational"
                   if variable in INFORMATIONAL
                   else "incompatible" if s["strict_variables"] else "undeclared")
        checks.append(_check(f"experimental.{variable}", "experimental", verdict,
                             {p: fb.get(p) for p in paths if p in fb or p in fc},
                             {p: fc.get(p) for p in paths if p in fb or p in fc},
                             f"{variable} differs ({', '.join(paths)})"
                             + ("" if declared or variable in INFORMATIONAL
                                else "; not declared as a compared variable")))
    for variable in s["variables"]:
        if variable not in diffs and variable != "assessments":
            note = s["declared"].get(variable)
            checks.append(_check(f"experimental.{variable}", "experimental",
                                 "declared_not_recorded" if note else "declared_no_difference",
                                 (note or {}).get("baseline"), (note or {}).get("candidate"),
                                 f"{variable} declared as compared variable; " + (
                                     "the difference is not recorded in the result sets "
                                     "and rests on the declaration" if note else
                                     "no difference recorded in the result sets")))
    same_cfg = baseline["configuration_fingerprint"] == candidate["configuration_fingerprint"]
    checks.append(_check("configuration_fingerprint", "experimental",
                         "equal" if same_cfg else "reported",
                         baseline["configuration_fingerprint"][:12],
                         candidate["configuration_fingerprint"][:12],
                         "evaluation configuration fingerprints "
                         + ("equal" if same_cfg else "differ (see the checks above)")))
    return _status(checks)


def _status(checks: list[dict]) -> dict:
    bad = [c for c in checks if c["verdict"] == "incompatible"]
    subset = any(c["verdict"] == "matched_subset" for c in checks)
    return {"status": "incompatible" if bad else "matched_subset" if subset else "compatible",
            "checks": checks,
            "incompatibilities": [f"{c['check']}: {c['message']}" for c in bad],
            "intentional": [c["check"] for c in checks if c["verdict"] == "intentional"],
            "undeclared": [c["check"] for c in checks if c["verdict"] == "undeclared"],
            "warnings": [c["message"] for c in checks if c["verdict"] == "warning"]}


# --------------------------------------------------------------------------
# Pairing
# --------------------------------------------------------------------------

def unit_key(rec: dict) -> tuple:
    return (rec["document_id"], -1 if rec["repetition"] is None else rec["repetition"],
            er.canonical(rec["unit"]))


def _index(records: list[dict]) -> tuple[dict, list]:
    out, dup = {}, []
    for r in records:
        k = unit_key(r)
        if k in out:
            dup.append(r["record_id"])
        out[k] = r
    return out, sorted(set(dup))


def outcome(rec: dict, view: str = "raw") -> str | None:
    if rec["component"] == "classification" and view == "effective":
        return rec["details"].get("effective_outcome")
    return rec["outcome"]


def actual(rec: dict, view: str = "raw") -> object:
    if rec["component"] == "classification" and view == "effective":
        return rec["details"].get("effective_label")
    return rec["actual_normalized"] if rec["actual_normalized"] is not None else rec["actual"]


def state(rec: dict | None, view: str = "raw") -> str:
    """One unit's comparable state (pending/unresolved are never outcomes)."""
    if rec is None:
        return "absent"
    if rec["eligibility"] != "eligible":
        return "not_eligible"
    if rec["execution_status"] in ("technical_failure", "not_run"):
        return rec["execution_status"]
    out = outcome(rec, view)
    if out is not None:
        return out
    if rec["outcome_basis"] == "not_scored":
        return "not_scored"  # informational unit (e.g. OCR document limits)
    return "pending" if rec["assessment"]["status"] == "pending" else "unresolved"


def subset_reason(b: dict, c: dict, taxonomies: tuple | None) -> str | None:
    """Why a unit pair is not demonstrably comparable across datasets (None: ok)."""
    comp = b["component"]
    if comp == "extraction":
        bb, cb = b["details"].get("binding"), c["details"].get("binding")
        if b["eligibility"] != "eligible" or c["eligibility"] != "eligible":
            return None  # reported as not eligible
        if not bb or not cb:
            return "reference identity not recorded (no slot binding)"
        if bb["reference_fingerprint"] != cb["reference_fingerprint"]:
            return "reference value differs"
        if bb["rules_fingerprint"] != cb["rules_fingerprint"]:
            return "evaluation rules differ"
        return None
    if comp == "classification":
        if b["expected"] != c["expected"]:
            return "reference label differs"
        if taxonomies is None:
            return "taxonomies not supplied"
        if b["expected"] not in taxonomies[0] or b["expected"] not in taxonomies[1]:
            return "reference label not in both taxonomies"
        return None
    if "critical" in b["unit"]:
        if (b["expected"], b["details"].get("kind")) != (c["expected"], c["details"].get("kind")):
            return "critical item differs"
        return None
    if b["outcome_basis"] == "not_scored" and c["outcome_basis"] == "not_scored":
        return None  # never scored (e.g. OCR document limits): no reference involved
    if "page" in b["unit"]:
        if b["eligibility"] != "eligible" or c["eligibility"] != "eligible":
            return None  # reported as not eligible
        rb = (b.get("input_ref") or {}).get("reference_sha256")
        rc = (c.get("input_ref") or {}).get("reference_sha256")
        if not rb or not rc:
            return "reference identity not recorded per unit"
        return None if rb == rc else "reference page differs"
    return "reference identity not recorded per unit"


def pair(baseline: dict, candidate: dict, settings: dict | None = None,
         taxonomies: tuple | None = None) -> dict:
    """Pair the records of two result sets by (document, repetition, unit)."""
    s = normalise_settings(settings)
    bi, bdup = _index(baseline["records"])
    ci, cdup = _index(candidate["records"])
    pairs, excluded = [], Counter()
    for k in sorted(set(bi) | set(ci)):
        b, c = bi.get(k), ci.get(k)
        reason = None
        if b and c and s["mode"] == "matched_subset":
            reason = subset_reason(b, c, taxonomies)
        pairs.append({"key": k, "baseline": b, "candidate": c, "subset_exclusion": reason})
        if reason:
            excluded[reason] += 1
    return {"pairs": pairs, "duplicates": {"baseline": bdup, "candidate": cdup},
            "subset_exclusions": dict(excluded)}


def _eligible_both(p: dict) -> bool:
    b, c = p["baseline"], p["candidate"]
    return bool(b and c and not p["subset_exclusion"] and b["eligibility"] == "eligible"
                and c["eligibility"] == "eligible")


def coverage(pairs: list[dict], view: str = "raw") -> dict:
    """Planned, executed, common, resolved, unmatched, failed, pending, excluded."""
    def side(name: str) -> dict:
        recs = [p[name] for p in pairs if p[name] is not None]
        el = [r for r in recs if r["eligibility"] == "eligible"]
        states = Counter(state(r, view) for r in el)
        return {"planned_units": len(recs), "eligible_units": len(el),
                "executed_units": sum(r["execution_status"] in ("success", "invalid_output")
                                      for r in el),
                "resolved_units": sum(v for k, v in states.items()
                                      if k not in RESOLVED_EXCLUDED),
                "technical_failures": states["technical_failure"],
                "not_run": states["not_run"], "pending": states["pending"],
                "unresolved_without_proposal": states["unresolved"],
                "documents": len({r["document_id"] for r in el}),
                "excluded": dict(Counter(f"{r['eligibility']}: {r['exclusion_reason']}"
                                         for r in recs if r["eligibility"] != "eligible"))}
    common = [p for p in pairs if p["baseline"] and p["candidate"]]
    elig = [p for p in common if _eligible_both(p)]
    resolved = [p for p in elig if state(p["baseline"], view) not in RESOLVED_EXCLUDED
                and state(p["candidate"], view) not in RESOLVED_EXCLUDED]
    return {
        "baseline": side("baseline"), "candidate": side("candidate"),
        "paired_units": len(common),
        "common_eligible_units": len(elig),
        "common_executed_units": sum(
            p["baseline"]["execution_status"] in ("success", "invalid_output")
            and p["candidate"]["execution_status"] in ("success", "invalid_output")
            for p in elig),
        "common_resolved_units": len(resolved),
        "common_documents": len({p["key"][0] for p in elig}),
        "common_resolved_documents": len({p["key"][0] for p in resolved}),
        "only_in_baseline": sum(p["candidate"] is None for p in pairs),
        "only_in_candidate": sum(p["baseline"] is None for p in pairs),
        "matched_subset_exclusions": dict(Counter(p["subset_exclusion"] for p in common
                                                  if p["subset_exclusion"])),
        "eligibility_differs": sum(p["baseline"]["eligibility"] != p["candidate"]["eligibility"]
                                   for p in common),
        "repetitions": {side: [None if r == -1 else r for r in
                               sorted({p["key"][1] for p in pairs if p[side]})]
                        for side in ("baseline", "candidate")},
    }


# --------------------------------------------------------------------------
# Individual changes
# --------------------------------------------------------------------------

def category(p: dict, rank: dict, view: str = "raw") -> str:
    b, c = p["baseline"], p["candidate"]
    if b is None:
        return "only_in_candidate"
    if c is None:
        return "only_in_baseline"
    if p["subset_exclusion"]:
        return "not_comparable"
    sb, sc = state(b, view), state(c, view)
    if sb == "not_eligible" and sc == "not_eligible":
        return "not_eligible_both"
    if "not_eligible" in (sb, sc):
        return "eligibility_changed"
    failed = ("technical_failure", "not_run")
    if sb in failed and sc in failed:
        return "technical_failure_both"
    if sc in failed:
        return "new_technical_failure"
    if sb in failed:
        return "technical_failure_resolved"
    if sb == "not_scored" or sc == "not_scored":
        return "not_scored_both" if sb == sc else "not_comparable"
    open_ = ("pending", "unresolved")
    if sb in open_ and sc in open_:
        return "unresolved_both"
    if sc in open_:
        return "newly_unresolved"
    if sb in open_:
        return "newly_resolved"
    if sb == "scored":  # OCR page: compare the edit rate (lower is better)
        rb, rc = page_rate(b), page_rate(c)
        if rb is None or rc is None:
            return "not_comparable"
        return "improved" if rc < rb else "regressed" if rc > rb else "unchanged"
    if sb == sc:
        return ("unchanged" if er.canonical(actual(b, view)) == er.canonical(actual(c, view))
                else "unchanged_output_changed")
    if sb not in rank or sc not in rank:
        return "not_comparable"
    if rank[sc] < rank[sb]:
        return "improved"
    if rank[sc] > rank[sb]:
        return "regressed"
    return "changed_error"


def page_rate(rec: dict) -> float | None:
    d = rec["details"]
    return d["char_edits"] / d["ref_chars"] if d.get("ref_chars") else None


def _annotation_index(annotations: list[dict]) -> dict:
    out: dict[tuple, list] = defaultdict(list)
    for a in annotations:
        if a.get("status") not in ("verified", "hypothesis"):
            raise ComparisonError("annotation status must be 'verified' or 'hypothesis'")
        k = (a["document_id"], -1 if a.get("repetition") is None else a["repetition"],
             er.canonical(a["unit"]))
        out[k].append({"cause": a["cause"], "source": a.get("source"),
                       "status": a["status"]})
    return out


def _provenance(rec: dict | None) -> dict | None:
    if rec is None:
        return None
    a = rec["assessment"]
    out = {"outcome_basis": rec["outcome_basis"], "assessment_status": a["status"],
           "proposed_outcome": a.get("proposed_outcome"), "source": a.get("source"),
           "assessment_id": (a.get("provenance") or {}).get("assessment_id"),
           "decision_kind": (a.get("provenance") or {}).get("decision_kind")}
    vr = rec["details"].get("value_review_resolution")
    if vr and vr.get("applied"):
        out["value_review"] = {"assessment_id": vr["applied"], "scope": vr.get("scope")}
    return out


def unit_change(p: dict, cat: str, view: str, filenames: dict, notes: dict) -> dict:
    b, c = p["baseline"], p["candidate"]
    ref = b or c
    unit = ref["unit"]
    notes_here = notes.get(p["key"], [])
    out = {
        "document_id": ref["document_id"],
        "filename": filenames.get(ref["document_id"]),
        "component": ref["component"], "unit": unit,
        "repetition": ref["repetition"],
        "expected": ref["expected_normalized"] if ref["expected_normalized"] is not None
        else ref["expected"],
        "baseline_actual": actual(b, view) if b else None,
        "candidate_actual": actual(c, view) if c else None,
        "baseline_outcome": state(b, view), "candidate_outcome": state(c, view),
        "category": cat,
        "baseline_provenance": _provenance(b), "candidate_provenance": _provenance(c),
        "evidence": {side: {"error": r["error"], "result_ref": r["result_ref"],
                            "input_ref": r["input_ref"]}
                     for side, r in (("baseline", b), ("candidate", c)) if r},
        "verified_causes": [n for n in notes_here if n["status"] == "verified"],
        "hypotheses": [n for n in notes_here if n["status"] == "hypothesis"],
    }
    if p["subset_exclusion"]:
        out["excluded_reason"] = p["subset_exclusion"]
    if ref["component"] == "ocr" and "page" in unit:
        out["baseline_page_rate"] = round(page_rate(b), 6) if b and b["outcome"] else None
        out["candidate_page_rate"] = round(page_rate(c), 6) if c and c["outcome"] else None
    return out


def transition_matrix(pairs: list[dict], view: str = "raw") -> dict:
    counts = Counter((state(p["baseline"], view), state(p["candidate"], view)) for p in pairs
                     if not p["subset_exclusion"])
    states = [x for x in STATE_ORDER if any(x in k for k in counts)]
    return {"states": states,
            "rows": "baseline", "columns": "candidate",
            "matrix": [[counts[(a, b)] for b in states] for a in states]}


# --------------------------------------------------------------------------
# Metrics
# --------------------------------------------------------------------------

def _get(d: object, path: str) -> object:
    for part in path.split("."):
        if not isinstance(d, dict) or part not in d:
            return None
        d = d[part]
    return d


# (name, value path, numerator path, denominator path, direction, unit set)
SPECS = {
    "extraction": [
        ("strict_accuracy", "overall.strict_accuracy", "overall.correct",
         "overall.resolved_slots", "higher", "mutually_resolved"),
        ("partial_inclusive_accuracy", "overall.partial_inclusive_accuracy", None,
         "overall.resolved_slots", "higher", "mutually_resolved"),
        ("strict_error_rate", "overall.strict_error_rate", None, "overall.resolved_slots",
         "lower", "mutually_resolved"),
        ("non_empty_reference_accuracy", "absence.present_accuracy", "absence.present_correct",
         "absence.present_reference_slots", "higher", "mutually_resolved"),
        ("absence_accuracy", "absence.absence_accuracy", "absence.correct_absences",
         "absence.absent_reference_slots", "higher", "mutually_resolved"),
        ("field_precision", "field_level.precision", None, None, "higher", "mutually_resolved"),
        ("field_recall", "field_level.recall", None, None, "higher", "mutually_resolved"),
        ("field_f1", "field_level.f1", None, None, "higher", "mutually_resolved"),
        ("value_precision", "value_level.precision", None, None, "higher",
         "mutually_resolved"),
        ("value_recall", "value_level.recall", None, None, "higher", "mutually_resolved"),
        ("value_f1", "value_level.f1", None, None, "higher", "mutually_resolved"),
        ("lower_bound", "overall.lower_bound", "overall.correct", "overall.scorable_slots",
         "higher", "common_eligible"),
        ("upper_bound", "overall.upper_bound", None, "overall.scorable_slots", "higher",
         "common_eligible"),
        ("coverage_resolved", "overall.coverage_resolved", "overall.resolved_slots",
         "overall.scorable_slots", "coverage", "common_eligible"),
        ("coverage_executed", "overall.coverage_executed", "overall.executed_slots",
         "overall.scorable_slots", "coverage", "common_eligible"),
        ("technical_failure_rate", "overall.technical_failure_rate",
         "overall.technical_failure_slots", "overall.scorable_slots", "lower",
         "common_eligible"),
        ("pending_slots", "overall.pending_slots", None, None, "count", "common_eligible"),
        ("unresolved_without_proposal", "overall.unresolved_without_proposal", None, None,
         "count", "common_eligible"),
    ],
    "classification": [
        ("accuracy", "accuracy", "correct", "units.scored_slots", "higher",
         "mutually_resolved"),
        ("error_rate", "error_rate", None, "units.scored_slots", "lower", "mutually_resolved"),
        ("macro_precision", "macro.precision", None, None, "higher", "mutually_resolved"),
        ("macro_recall", "macro.recall", None, None, "higher", "mutually_resolved"),
        ("macro_f1", "macro.f1", None, None, "higher", "mutually_resolved"),
        ("micro_f1", "micro.f1", None, None, "higher", "mutually_resolved"),
        ("invalid_output_rate", "invalid_output_rate", "invalid_outputs", "units.scored_slots",
         "lower", "mutually_resolved"),
        ("coverage", "coverage", "units.scored_slots", "units.eligible_slots", "coverage",
         "common_eligible"),
        ("technical_failure_slots", "technical_failure_slots", None, None, "count",
         "common_eligible"),
    ],
    "ocr": [
        ("cer_micro", "all_scored_pages.cer_micro", None,
         "all_scored_pages.char_reference_units", "lower", "mutually_resolved"),
        ("wer_micro", "all_scored_pages.wer_micro", None,
         "all_scored_pages.word_reference_units", "lower", "mutually_resolved"),
        ("cer_macro", "all_scored_pages.cer_macro", None, "all_scored_pages.pages", "lower",
         "mutually_resolved"),
        ("wer_macro", "all_scored_pages.wer_macro", None, "all_scored_pages.pages", "lower",
         "mutually_resolved"),
        ("cer_document_macro", "all_scored_pages.cer_document_macro", None,
         "all_scored_pages.documents", "lower", "mutually_resolved"),
        ("cer_median", "all_scored_pages.cer_median", None, "all_scored_pages.pages", "lower",
         "mutually_resolved"),
        ("token_recall", "all_scored_pages.token_recall_micro", None, None, "higher",
         "mutually_resolved"),
        ("token_precision", "all_scored_pages.token_precision_micro", None, None, "higher",
         "mutually_resolved"),
        ("reliable_cer_micro", "reliable_pages.cer_micro", None,
         "reliable_pages.char_reference_units", "lower", "mutually_resolved"),
        ("checkbox_recoverable_rate", "checkboxes.recoverable_rate", "checkboxes.recoverable",
         "checkboxes.total", "higher", "mutually_resolved"),
        ("page_technical_failure_rate", "pages.technical_failure_rate", "pages.failed",
         "pages.planned", "lower", "common_eligible"),
    ],
}


def _direction(direction: str, diff: float | None) -> str:
    if diff is None:
        return "undefined"
    if direction in ("coverage", "count"):
        return "no_change" if diff == 0 else ("increase" if diff > 0 else "decrease")
    if diff == 0:
        return "no_change"
    better = diff > 0 if direction == "higher" else diff < 0
    return "improvement" if better else "deterioration"


def metric_row(name: str, mb: dict, mc: dict, value: str, num: str | None, den: str | None,
               direction: str, units: str) -> dict:
    b, c = _get(mb, value), _get(mc, value)
    nums = [_get(mb, num), _get(mc, num), _get(mb, den), _get(mc, den)] if num and den else []
    if len(nums) == 4 and all(isinstance(x, int) for x in nums) and nums[2] and nums[3]:
        diff, basis = round(nums[1] / nums[3] - nums[0] / nums[2], 6), "exact counts"
    elif isinstance(b, (int, float)) and isinstance(c, (int, float)):
        diff, basis = round(c - b, 6), "reported (rounded) values"
    else:
        diff, basis = None, None
    is_rate = direction != "count"
    return {"metric": name, "units": units, "baseline": b, "candidate": c,
            "difference": diff, "difference_basis": basis,
            "difference_pp": round(diff * 100, 2) if diff is not None and is_rate else None,
            "numerator": {"baseline": _get(mb, num), "candidate": _get(mc, num)} if num
            else None,
            "denominator": {"baseline": _get(mb, den), "candidate": _get(mc, den)} if den
            else None,
            "direction": {"higher": "higher is better", "lower": "lower is better",
                          "coverage": "coverage (not a quality score)",
                          "count": "count"}[direction],
            "change": _direction(direction, diff)}


def component_metrics(component: str, records: list[dict], labels: list[str] | None,
                      unsupported: str | None, view: str) -> dict:
    if component == "extraction":
        return ex.metrics(records)
    if component == "classification":
        return ec.metrics(records, labels or sorted({r["expected"] for r in records
                                                     if r["expected"]}), unsupported, view)
    return eo.metrics(records)


def _subsets(pairs: list[dict], view: str) -> dict[str, list[dict]]:
    elig = [p for p in pairs if _eligible_both(p)]
    resolved = [p for p in elig if state(p["baseline"], view) not in RESOLVED_EXCLUDED
                and state(p["candidate"], view) not in RESOLVED_EXCLUDED]
    return {"common_eligible": elig, "mutually_resolved": resolved}


def compare_metrics(component: str, pairs: list[dict], view: str,
                    labels: tuple | None = None, unsupported: str | None = None) -> dict:
    out = {}
    for units, sel in _subsets(pairs, view).items():
        mb = component_metrics(component, [p["baseline"] for p in sel],
                               labels[0] if labels else None, unsupported, view)
        mc = component_metrics(component, [p["candidate"] for p in sel],
                               labels[1] if labels else None, unsupported, view)
        rows = [metric_row(n, mb, mc, v, num, den, d, u)
                for n, v, num, den, d, u in SPECS[component] if u == units]
        if component == "extraction" and units == "mutually_resolved":
            for f in sorted(set(mb["per_field"]) | set(mc["per_field"])):
                rows.append(metric_row(f"strict_accuracy[{f}]", mb, mc,
                                       f"per_field.{f}.strict_accuracy",
                                       f"per_field.{f}.correct",
                                       f"per_field.{f}.resolved_slots", "higher", units))
        if component == "ocr" and units == "mutually_resolved":
            for k in sorted(set(mb["critical"]) | set(mc["critical"])):
                rows.append(metric_row(f"critical_exact_rate[{k}]", mb, mc,
                                       f"critical.{k}.exact_rate", f"critical.{k}.exact",
                                       f"critical.{k}.in_scope", "higher", units))
        out[units] = {"units": len(sel), "documents": len({p["key"][0] for p in sel}),
                      "metrics": rows}
    return out


def unpaired_summary(env: dict, labels: list[str] | None, unsupported: str | None,
                     view: str) -> dict:
    m = component_metrics(env["component"], env["records"], labels, unsupported, view)
    rows = {}
    for name, value, num, den, _d, _u in SPECS[env["component"]]:
        rows[name] = {"value": _get(m, value), "numerator": _get(m, num) if num else None,
                      "denominator": _get(m, den) if den else None}
    return rows


# --------------------------------------------------------------------------
# Statistics
# --------------------------------------------------------------------------

def _doc_parts(sel: list[dict], num, den) -> list[tuple]:
    docs: dict[str, list] = defaultdict(list)
    for p in sel:
        docs[p["key"][0]].append(p)
    return [(d, sum(num(p["baseline"]) for p in ps), sum(den(p["baseline"]) for p in ps),
             sum(num(p["candidate"]) for p in ps), sum(den(p["candidate"]) for p in ps))
            for d, ps in sorted(docs.items())]


def statistics(component: str, pairs: list[dict], view: str, boot: dict) -> dict:
    sub = _subsets(pairs, view)
    one = lambda r: 1
    estimates = {}

    def est(name: str, sel: list[dict], num, den, units: str, note: str) -> None:
        parts = _doc_parts(sel, num, den)
        estimates[name] = {"units": units, "aggregation": note,
                           "paired_units": len(sel),
                           **st.paired_cluster_bootstrap(parts, boot["resamples"],
                                                         boot["seed"], boot["level"])}

    if component in ("extraction", "classification"):
        correct = lambda r: int(outcome(r, view) == "correct")
        est("accuracy", sub["mutually_resolved"], correct, one, "mutually_resolved",
            "correct / resolved units, micro over documents")
        est("lower_bound", sub["common_eligible"], correct, one, "common_eligible",
            "correct / eligible units (unresolved counted as not correct)")
    if component == "extraction":
        present = [p for p in sub["mutually_resolved"]
                   if not matching.empty(p["baseline"]["expected_normalized"])]
        est("non_empty_reference_accuracy", present, correct, one, "mutually_resolved",
            "correct / resolved units with a non-empty reference value")
    if component == "ocr":
        pages = [p for p in sub["mutually_resolved"] if "page" in p["baseline"]["unit"]]
        est("cer_micro", pages, lambda r: r["details"]["char_edits"],
            lambda r: r["details"]["ref_chars"], "mutually_resolved",
            "character edits / reference characters (lower is better)")
        est("wer_micro", pages, lambda r: r["details"]["word_edits"],
            lambda r: r["details"]["ref_words"], "mutually_resolved",
            "word edits / reference words (lower is better)")
    return {"method": {
        "resampling_unit": "document (all paired fields, pages and repetitions of a "
                           "document stay together)",
        "statistic": "difference candidate - baseline of micro-aggregated ratios",
        "interval": "percentile", "resamples": boot["resamples"], "seed": boot["seed"],
        "level": boot["level"],
        "small_sample_documents": st.SMALL_SAMPLE_DOCUMENTS,
        "interpretation": "descriptive uncertainty of the paired difference; units are not "
                          "treated as independent; no significance test",
    }, "estimates": estimates}


def bounds(pairs: list[dict], view: str) -> dict | None:
    """Range of the strict-accuracy difference over all common eligible units
    when every unresolved unit could be correct or not correct."""
    elig = _subsets(pairs, view)["common_eligible"]
    if not elig:
        return None
    n = len(elig)

    def side(name: str) -> tuple[int, int]:
        states = [state(p[name], view) for p in elig]
        return (sum(s_ == "correct" for s_ in states),
                sum(s_ in ("pending", "unresolved") for s_ in states))
    cb, ub = side("baseline")
    cc, uc = side("candidate")
    return {"units": n,
            "baseline": {"lower": st.ratio(cb, n), "upper": st.ratio(cb + ub, n),
                         "undecided": ub},
            "candidate": {"lower": st.ratio(cc, n), "upper": st.ratio(cc + uc, n),
                          "undecided": uc},
            "difference_range": [round((cc - cb - ub) / n, 4), round((cc + uc - cb) / n, 4)],
            "note": "worst and best case for undecided units (pending or unresolved; "
                    "technical failures count as not correct, as in the S3 bounds); no "
                    "assumption that undecided units resemble resolved units"}


def per_document(pairs: list[dict], cats: list[str], view: str) -> list[dict]:
    rows: dict[str, dict] = {}
    for p, cat in zip(pairs, cats, strict=True):
        d = rows.setdefault(p["key"][0], {"document_id": p["key"][0], "paired_units": 0,
                                          "eligible_units": 0, "baseline_correct": 0,
                                          "candidate_correct": 0, **dict.fromkeys(CATEGORIES, 0)})
        d[cat] += 1
        if p["baseline"] and p["candidate"]:
            d["paired_units"] += 1
        if _eligible_both(p):
            d["eligible_units"] += 1
            d["baseline_correct"] += state(p["baseline"], view) in ("correct", "exact",
                                                                    "recoverable")
            d["candidate_correct"] += state(p["candidate"], view) in ("correct", "exact",
                                                                      "recoverable")
    out = []
    for d in rows.values():
        d["correct_difference"] = d["candidate_correct"] - d["baseline_correct"]
        d["repetitions"] = len({p["key"][1] for p in pairs
                                if p["key"][0] == d["document_id"] and p["key"][1] != -1})
        out.append({k: v for k, v in d.items() if v or k in (
            "document_id", "paired_units", "eligible_units", "baseline_correct",
            "candidate_correct", "correct_difference", "repetitions")})
    return sorted(out, key=lambda r: r["document_id"])


# --------------------------------------------------------------------------
# Comparison
# --------------------------------------------------------------------------

def _side_info(env: dict) -> dict:
    return {"run_id": env["run_id"], "component": env["component"],
            "dataset": env["dataset"],
            "configuration_fingerprint": env["configuration_fingerprint"],
            "records_fingerprint": er.fingerprint(env["records"]),
            "records": len(env["records"]), "sources": env["sources"],
            "rescored_from": env["configuration"].get("rescored_from"),
            "assessment_state": _assessment_state(env)}


def change_view(pairs: list[dict], rank: dict, view: str, filenames: dict,
                notes: dict, include_unchanged: bool) -> dict:
    cats = [category(p, rank, view) for p in pairs]
    units = [unit_change(p, c, view, filenames, notes) for p, c in zip(pairs, cats, strict=True)
             if include_unchanged or c not in ("unchanged", "not_eligible_both",
                                                "not_scored_both")]
    return {"summary": {c: n for c, n in sorted(Counter(cats).items(),
                                                key=lambda kv: CATEGORIES.index(kv[0]))},
            "unchanged_correctness": sum(c in ("unchanged", "unchanged_output_changed")
                                         for c in cats),
            "transition_matrix": transition_matrix(pairs, view),
            "per_document": per_document(pairs, cats, view),
            "units": units}


def compare(baseline: dict, candidate: dict, settings: dict | None = None, *,
            taxonomies: tuple | None = None, unsupported: str | None = None,
            filenames: dict | None = None) -> dict:
    """Compare two result envelopes; returns the comparison artifact.

    ``taxonomies``: (baseline labels, candidate labels) for classification;
    ``unsupported``: the unsupported label; ``filenames``: {document ID:
    original filename}. An incompatible comparison returns an artifact with
    ``status == "refused"`` and the diagnostics, without metrics.
    """
    s = normalise_settings(settings)
    compat = check_compatibility(baseline, candidate, s, taxonomies)
    head = {"format": COMPARISON_FORMAT, "format_version": COMPARISON_VERSION,
            "settings": s}
    if compat["status"] == "incompatible":
        sides = {}
        for name, env in (("baseline", baseline), ("candidate", candidate)):
            try:
                sides[name] = _side_info(env)
            except (KeyError, TypeError):
                sides[name] = None
        art = {**head, "status": "refused", **sides, "compatibility": compat,
               "limitations": ["comparison refused: " + "; ".join(compat["incompatibilities"])]}
        art["comparison_id"] = "C-" + er.fingerprint(art)[:20]
        return art
    comp = baseline["component"]
    paired = pair(baseline, candidate, s, taxonomies)
    dups = paired["duplicates"]
    if dups["baseline"] or dups["candidate"]:
        compat["checks"].append(_check("duplicates", "required", "incompatible",
                                       dups["baseline"][:20], dups["candidate"][:20],
                                       "duplicate evaluation units"))
        compat.update(_status(compat["checks"]))
        art = {**head, "status": "refused", "baseline": _side_info(baseline),
               "candidate": _side_info(candidate), "compatibility": compat,
               "limitations": ["comparison refused: duplicate evaluation units"]}
        art["comparison_id"] = "C-" + er.fingerprint(art)[:20]
        return art
    pairs = paired["pairs"]
    rank = s.get("outcome_rank") or DEFAULT_RANK[comp]
    view = s["view"]
    notes = _annotation_index(s["annotations"])
    filenames = filenames or {}
    labels = (sorted(taxonomies[0]), sorted(taxonomies[1])) if taxonomies else None
    cov = coverage(pairs, view)
    art = {
        **head,
        "status": compat["status"],
        "label": ("MATCHED-SUBSET comparison: only units with demonstrably equal "
                  "reference values, rules and units; not a comparison of the datasets"
                  if compat["status"] == "matched_subset" else "paired comparison"),
        "component": comp, "view": view if comp == "classification" else None,
        "baseline": _side_info(baseline), "candidate": _side_info(candidate),
        "compatibility": compat,
        "pairing": {"key": ["document_id", "repetition", "unit"], **cov},
        "metrics": {
            "paired": compare_metrics(comp, pairs, view, labels, unsupported),
            "unpaired": {
                "label": "each result set on its own units; NOT a paired comparison",
                "baseline": unpaired_summary(baseline, labels[0] if labels else None,
                                             unsupported, view),
                "candidate": unpaired_summary(candidate, labels[1] if labels else None,
                                              unsupported, view)},
        },
        "outcome_rank": rank,
        "changes": change_view(pairs, rank, view, filenames, notes,
                               s.get("include_unchanged_units", True)),
        "statistics": statistics(comp, pairs, view, s["bootstrap"]),
        "unresolved_bounds": bounds(pairs, view) if comp == "extraction" else None,
    }
    if s["provisional"] and comp == "extraction":
        prov = [{**p, "baseline": ex.provisional([p["baseline"]])[0] if p["baseline"] else None,
                 "candidate": ex.provisional([p["candidate"]])[0] if p["candidate"] else None}
                for p in pairs]
        art["provisional"] = {
            "label": "PROVISIONAL - pending (not approved) proposals stand in for outcomes; "
                     "not an approved comparison result",
            "changes": {k: v for k, v in change_view(prov, rank, view, filenames, notes,
                                                     False).items() if k != "units"},
            "metrics": compare_metrics(comp, prov, view, labels, unsupported)}
    art["limitations"] = limitations(art)
    art["comparison_id"] = "C-" + er.fingerprint(art)[:20]
    return art


def limitations(art: dict) -> list[str]:
    out = []
    cov, compat = art["pairing"], art["compatibility"]
    if art["status"] == "matched_subset":
        out.append("Matched-subset comparison: figures describe only the units with "
                   "demonstrably equal references and rules "
                   f"({cov['common_eligible_units']} units); they are not dataset-level "
                   "results.")
    if cov["common_resolved_units"] < cov["common_eligible_units"]:
        out.append(f"Accuracy-type metrics use the {cov['common_resolved_units']} mutually "
                   f"resolved units of {cov['common_eligible_units']} common eligible units; "
                   "the resolved subset is not shown to be representative of the "
                   "unresolved units (see unresolved_bounds and coverage).")
    if cov["only_in_baseline"] or cov["only_in_candidate"]:
        out.append(f"Unmatched units: {cov['only_in_baseline']} only in the baseline, "
                   f"{cov['only_in_candidate']} only in the candidate; they are not in "
                   "the paired metrics.")
    if cov["repetitions"]["baseline"] != cov["repetitions"]["candidate"]:
        out.append("Repetition identifiers differ between the result sets.")
    if compat["undeclared"]:
        out.append("Undeclared configuration differences: "
                   + ", ".join(compat["undeclared"])
                   + ". Any change may be due to them as well as to the declared variables.")
    out.extend(compat["warnings"])
    for name, e in art["statistics"]["estimates"].items():
        if e.get("small_sample"):
            out.append(f"{name}: only {e['documents']} documents; the bootstrap interval "
                       "is unreliable for so few documents.")
        if e.get("reason"):
            out.append(f"{name}: {e['reason']}.")
    out.append("Changes are reported per unit; causes are not inferred (only supplied "
               "annotations are shown, verified causes separately from hypotheses).")
    return out


# --------------------------------------------------------------------------
# Output
# --------------------------------------------------------------------------

def write(art: dict, out: Path) -> None:
    for name in ("comparison.json", "COMPARISON.md"):
        if (out / name).exists():
            raise FileExistsError(f"refusing to overwrite {out / name}")
    out.mkdir(parents=True, exist_ok=True)
    (out / "comparison.json").write_text(
        json.dumps(art, ensure_ascii=False, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    (out / "COMPARISON.md").write_text(summary_markdown(art), encoding="utf-8")


def _pp(v: float | None) -> str:
    return "–" if v is None else f"{v:.2f}"


def _short(text: str, limit: int = 100) -> str:
    return text if len(text) <= limit else text[:limit - 3] + "..."


def _fmt(v: object) -> str:
    if v is None:
        return "–"
    if isinstance(v, float):
        return f"{v:.4f}"
    if isinstance(v, (dict, list)):
        text = json.dumps(v, ensure_ascii=False, sort_keys=True)
        return text if len(text) <= 80 else text[:77] + "..."
    return str(v)


def summary_markdown(art: dict, max_units: int = 200) -> str:
    """Readable summary for checking a comparison (the report generator is S7)."""
    b, c = art["baseline"] or {}, art["candidate"] or {}
    lines = [f"# Comparison {art['comparison_id']}", "",
             f"- Status: **{art['status']}**" + (f" – {art['label']}" if art.get("label")
                                                 else ""),
             (f"- Baseline: `{b.get('run_id')}` (records "
              f"{_fmt(b.get('records_fingerprint'))[:12]})"),
             (f"- Candidate: `{c.get('run_id')}` (records "
              f"{_fmt(c.get('records_fingerprint'))[:12]})"),
             f"- Declared variables: {', '.join(art['settings']['variables']) or 'none'}", "",
             "## Compatibility", "", "| Check | Category | Verdict | Message |",
             "|---|---|---|---|"]
    for ch in art["compatibility"]["checks"]:
        lines.append(f"| {ch['check']} | {ch['category']} | {ch['verdict']} | "
                     f"{ch['message'].replace('|', '/')} |")
    if art["status"] == "refused":
        lines += ["", "## Refused", ""] + [f"- {m}" for m in
                                           art["compatibility"]["incompatibilities"]]
        return "\n".join(lines) + "\n"
    p = art["pairing"]
    lines += ["", "## Pairing and coverage", "", "| | Baseline | Candidate |", "|---|---:|---:|"]
    for k in ("planned_units", "eligible_units", "executed_units", "resolved_units",
              "technical_failures", "not_run", "pending", "unresolved_without_proposal",
              "documents"):
        lines.append(f"| {k} | {p['baseline'][k]} | {p['candidate'][k]} |")
    lines += ["", (f"Paired units {p['paired_units']}; common eligible "
                   f"{p['common_eligible_units']}; common executed "
                   f"{p['common_executed_units']}; common resolved "
                   f"{p['common_resolved_units']} ({p['common_resolved_documents']} "
                   f"documents); only in baseline {p['only_in_baseline']}; only in "
                   f"candidate {p['only_in_candidate']}; eligibility differs "
                   f"{p['eligibility_differs']}."), ""]
    for side in ("baseline", "candidate"):
        if p[side]["excluded"]:
            lines.append(f"Excluded ({side}): " + "; ".join(
                f"{_short(k)} ×{v}" for k, v in sorted(p[side]["excluded"].items())))
    if p["matched_subset_exclusions"]:
        lines.append("Matched-subset exclusions: " + "; ".join(
            f"{k} ×{v}" for k, v in sorted(p["matched_subset_exclusions"].items())))
    lines += ["", "## Paired metrics", ""]
    for units, block in art["metrics"]["paired"].items():
        lines += [f"### {units} ({block['units']} units, {block['documents']} documents)", "",
                  ("| Metric | Baseline | Candidate | Δ | Δ pp | Denominator (b/c) | "
                   "Direction | Change |"), "|---|---:|---:|---:|---:|---:|---|---|"]
        for m in block["metrics"]:
            den = m["denominator"] or {}
            lines.append(f"| {m['metric']} | {_fmt(m['baseline'])} | {_fmt(m['candidate'])} | "
                         f"{_fmt(m['difference'])} | {_pp(m['difference_pp'])} | "
                         f"{_fmt(den.get('baseline'))}/{_fmt(den.get('candidate'))} | "
                         f"{m['direction']} | {m['change']} |")
        lines.append("")
    ch = art["changes"]
    lines += ["## Individual changes", "", "| Category | Units |", "|---|---:|"]
    lines += [f"| {k} | {v} |" for k, v in ch["summary"].items()]
    tm = ch["transition_matrix"]
    lines += ["", "Transition matrix (rows: baseline, columns: candidate):", "",
              "| | " + " | ".join(tm["states"]) + " |",
              "|---|" + "---:|" * len(tm["states"])]
    for s_, row in zip(tm["states"], tm["matrix"], strict=True):
        lines.append(f"| {s_} | " + " | ".join(str(x) for x in row) + " |")
    lines += ["", "## Statistics", "",
              (f"Method: {art['statistics']['method']['statistic']}; resampling unit: "
               f"{art['statistics']['method']['resampling_unit']}; "
               f"{art['statistics']['method']['resamples']} resamples, seed "
               f"{art['statistics']['method']['seed']}, level "
               f"{art['statistics']['method']['level']}."), "",
              "| Estimate | Units | Documents | Baseline | Candidate | Δ | Interval |",
              "|---|---:|---:|---:|---:|---:|---|"]
    for name, e in art["statistics"]["estimates"].items():
        interval = (f"[{e['low']:.4f}, {e['high']:.4f}]" if e["low"] is not None
                    else e.get("reason", "–"))
        lines.append(f"| {name} | {e['paired_units']} | {e['documents']} | "
                     f"{_fmt(e['baseline'])} | {_fmt(e['candidate'])} | "
                     f"{_fmt(e['difference'])} | {interval} |")
    if art.get("unresolved_bounds"):
        ub = art["unresolved_bounds"]
        lines += ["", (f"Undecided-unit bounds over {ub['units']} common eligible units: "
                       f"baseline [{ub['baseline']['lower']}, {ub['baseline']['upper']}], "
                       f"candidate [{ub['candidate']['lower']}, "
                       f"{ub['candidate']['upper']}], difference range "
                       f"{ub['difference_range']}.")]
    if art.get("provisional"):
        pv = art["provisional"]
        lines += ["", "## " + pv["label"], "", "| Category | Units |", "|---|---:|"]
        lines += [f"| {k} | {v} |" for k, v in pv["changes"]["summary"].items()]
    changed = [u for u in ch["units"] if u["category"] not in (
        "unchanged", "not_eligible_both", "not_scored_both")]
    lines += ["", f"## Changed units ({len(changed)}; first {max_units} shown)", "",
              "| Document | Unit | Rep. | Baseline | Candidate | Category | Causes |",
              "|---|---|---:|---|---|---|---|"]
    for u in changed[:max_units]:
        causes = "; ".join(f"{n['status']}: {n['cause']}"
                           for n in u["verified_causes"] + u["hypotheses"])
        lines.append(f"| {u['document_id']} | {_fmt(u['unit'])} | {_fmt(u['repetition'])} | "
                     f"{u['baseline_outcome']} | {u['candidate_outcome']} | {u['category']} | "
                     f"{causes.replace('|', '/') or '–'} |")
    lines += ["", "## Limitations", ""] + [f"- {x}" for x in art["limitations"]]
    return "\n".join(lines) + "\n"
