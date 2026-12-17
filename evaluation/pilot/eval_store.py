"""Versioned semantic assessment store (#518, stage S4).

One store per dataset: a directory with

``store.json``         header (format, version, dataset ID, schema summary);
``assessments.jsonl``  append-only log, one assessment *version* per line;
``origins.jsonl``      append-only log of how each version entered the store:
                       ``store_action`` (written by a lifecycle method of this
                       store: approve, reject, correct, flag, revise, decide) or
                       ``import`` (``import_assessment``: migration, proposals).
                       The store writes it itself; it never comes from the
                       fields of an imported record.

Nothing is ever rewritten. Every lifecycle action (approve, reject, correct,
flag for review, revise) appends a new version that names the version it
replaces in ``supersedes``; the replaced version becomes *superseded*
(derived, not stored). The assessment ID is a content hash, so

- repeated imports of the same content are idempotent (same ID -> duplicate);
- a modified line is detected on load (ID no longer matches the content);
- a version can be superseded only once (no silent parallel branches).

An assessment is bound to (dataset, document, field, unit, normalised actual
value) and carries the fingerprints that decide whether it may be reused:
reference value, evaluation rules and - when the decision depends on the
input - the input context. Compatibility is computed from these structured
fields only (``compatibility``); rationales are never parsed at evaluation
time.

Reviewer: ``{"id": <identity>, "role": <role>}``; approve, reject, correct,
decide and flag need both, and a non-human role (``NON_HUMAN_ROLES``) is
refused.

Approval eligibility (one policy for every path that lets an assessment
change a result: ``StoreResolver``, ``ValueReviewGate``, ``value_reviews``,
``layer_records``, and through them rescoring): see
``AssessmentStore.eligibility``. Only an approval that a person recorded
through a lifecycle action of this store counts. An imported version never
acquires trusted approval from its own ``status``, ``action``, ``reviewer`` or
dates; a person confirms it first (``approve`` a pending import, ``correct``
an approved one, e.g. with ``bceval review apply``).

Trust model (trusted local operator): there is no authentication. The store
trusts the person who runs its lifecycle actions on this machine and the
integrity of the store folder; a reviewer entry names who decided, it does
not prove it. Anyone who can write the folder can forge entries (including
``origins.jsonl``); protect the dataset folder accordingly (owner-only access,
see README section 12). Content IDs detect accidental or partial edits of
``assessments.jsonl``, not deliberate forgery.
"""

from __future__ import annotations

import copy
import json
import os
from collections import Counter, defaultdict
from pathlib import Path

import eval_results as er
import matching
import score_corrections as sc

STORE_FORMAT = "bescheidcheck-assessment-store"
STORE_VERSION = 1
HEADER = "store.json"
LOG = "assessments.jsonl"
ORIGINS = "origins.jsonl"
ORIGIN_VALUES = ("store_action", "import")
# Store actions that record a human approval and pass ``_check_reviewer``.
REVIEWED_APPROVALS = ("approve", "correct", "decide")

STATUSES = ("pending", "approved", "rejected", "needs_review")
KINDS = ("human_decision", "ai_proposal", "ai_proposal_human_approved", "deterministic",
         "unknown")
OUTCOMES = ("correct", "partial", "missing", "incorrect", "extra", "uncertain")
REUSABLE_OUTCOMES = ("correct", "partial", "missing", "incorrect", "extra")
DEPENDENCIES = ("none", "input_truncation", "input_text", "unknown")
ROOT_ACTIONS = {"import", "propose", "decide"}
# (status of the replaced version, status of the new version) -> permitted actions
TRANSITIONS = {
    ("pending", "approved"): {"approve"},
    ("pending", "rejected"): {"reject"},
    ("pending", "pending"): {"revise"},
    ("pending", "needs_review"): {"flag"},
    ("needs_review", "approved"): {"approve"},
    ("needs_review", "rejected"): {"reject"},
    ("needs_review", "pending"): {"revise"},
    ("approved", "approved"): {"correct"},
    ("approved", "needs_review"): {"flag"},
}
NON_HUMAN_ROLES = sc.NON_HUMAN_ROLES  # one rule for store and score corrections
FIELDS = ("record_version", "dataset_id", "document_id", "field", "unit", "reference",
          "actual", "rules", "rules_fingerprint", "context", "context_fingerprint",
          "evidence", "status", "decision_kind", "proposed_outcome", "approved_outcome",
          "item_decisions", "rationale", "reviewer", "created_at", "approved_at", "source",
          "provenance", "provenance_gaps", "runs", "layer", "supersedes", "action",
          "action_reason")
FIELD_UNIT = {"kind": "field"}


class AssessmentError(ValueError):
    pass


# --------------------------------------------------------------------------
# Building blocks
# --------------------------------------------------------------------------

def value_fingerprint(field: str, value: object,
                      kinds: matching.Kinds = matching.DEFAULT_KINDS) -> str:
    """Fingerprint of a normalised value (``matching.normalize``)."""
    return er.fingerprint(matching.normalize(field, value, kinds))


def rules_spec(field_spec: dict, scope: str, assessment_rules: str | None) -> dict:
    """Rules an assessment depends on: matching version and kind, scoring scope
    and the named semantic assessment rule set."""
    return {"matching_version": matching.MATCHING_VERSION,
            "field_type": field_spec["type"], "matching": field_spec["matching"],
            "scope": scope, "assessment_rules": assessment_rules}


def context_spec(dependency: str, input_context: dict | None = None, basis: str = "") -> dict:
    """``dependency``: none | input_truncation | input_text | unknown.

    ``input_context``: {"input_sha256", "truncated", "input_path"} of the input
    the decision was made on (``None`` if unknown).
    """
    if dependency not in DEPENDENCIES:
        raise AssessmentError(f"unknown context dependency {dependency!r}")
    return {"dependency": dependency, "input": input_context, "basis": basis}


def new_assessment(**values: object) -> dict:
    """A complete assessment version with defaults and its content ID."""
    rec = dict.fromkeys(FIELDS)
    rec.update(record_version=STORE_VERSION, unit=dict(FIELD_UNIT), evidence=[], runs=[],
               provenance={}, provenance_gaps=[], status="pending",
               decision_kind="unknown", action="import")
    unknown = set(values) - set(FIELDS)
    if unknown:
        raise AssessmentError(f"unknown assessment keys: {sorted(unknown)}")
    rec.update(values)
    rec["rules_fingerprint"] = er.fingerprint(rec["rules"])
    rec["context_fingerprint"] = er.fingerprint(
        {k: rec["context"].get(k) for k in ("dependency", "input")}) if rec["context"] else None
    rec["assessment_id"] = assessment_id(rec)
    return rec


def approval_record(a: dict) -> dict:
    """The approval of a store version in the ``score_corrections`` format."""
    return {"status": a["status"], "reviewer": a["reviewer"],
            "approved_at": a["approved_at"],
            "source": f"assessment store {a['assessment_id']} (action {a['action']})"}


def assessment_id(rec: dict) -> str:
    return "A-" + er.fingerprint({k: v for k, v in rec.items() if k != "assessment_id"})[:20]


def binding(rec: dict) -> tuple:
    return (rec["dataset_id"], rec["document_id"], rec["field"], er.canonical(rec["unit"]),
            rec["actual"]["fingerprint"])


def check_record(rec: dict) -> None:
    """Structural checks of one version (independent of the store)."""
    rid = rec.get("assessment_id")
    missing = [k for k in FIELDS if k not in rec]
    if missing:
        raise AssessmentError(f"{rid}: missing keys {missing}")
    if assessment_id(rec) != rid:
        raise AssessmentError(f"{rid}: content does not match its ID (modified record)")
    if rec["status"] not in STATUSES or rec["decision_kind"] not in KINDS:
        raise AssessmentError(f"{rid}: status {rec['status']!r} / kind {rec['decision_kind']!r}")
    for key in ("proposed_outcome", "approved_outcome"):
        if rec[key] is not None and rec[key] not in OUTCOMES:
            raise AssessmentError(f"{rid}: {key} {rec[key]!r}")
    if rec["status"] == "approved":
        if rec["approved_outcome"] is None:
            raise AssessmentError(f"{rid}: approved without an approved outcome")
        if rec["decision_kind"] == "ai_proposal":
            raise AssessmentError(f"{rid}: an AI proposal cannot be approved without a "
                                  "human approval (kind ai_proposal_human_approved)")
    elif rec["approved_outcome"] is not None:
        raise AssessmentError(f"{rid}: approved outcome on a {rec['status']} assessment")
    if rec["context"]["dependency"] not in DEPENDENCIES:
        raise AssessmentError(f"{rid}: context dependency")
    if rec["supersedes"] is None and rec["action"] not in ROOT_ACTIONS:
        raise AssessmentError(f"{rid}: action {rec['action']!r} needs a superseded version")
    if rec["action"] in ("approve", "reject", "correct", "decide", "flag"):
        _check_reviewer(rec)


def _check_reviewer(rec: dict) -> None:
    rev = rec["reviewer"] or {}
    if not (str(rev.get("id") or "").strip() and str(rev.get("role") or "").strip()):
        raise AssessmentError(f"{rec['assessment_id']}: {rec['action']} needs a reviewer "
                              "identity and role")
    if str(rev.get("role", "")).casefold() in NON_HUMAN_ROLES:
        raise AssessmentError(f"{rec['assessment_id']}: {rec['action']} by a non-human "
                              f"reviewer role {rev.get('role')!r}")
    if not rec["created_at"]:
        raise AssessmentError(f"{rec['assessment_id']}: {rec['action']} needs a timestamp")


# --------------------------------------------------------------------------
# Store
# --------------------------------------------------------------------------

class AssessmentStore:
    """Append-only assessment store in a directory (see module docstring)."""

    def __init__(self, root: Path | str):
        self.root = Path(root)
        header = self.root / HEADER
        if not header.is_file():
            raise AssessmentError(f"no assessment store at {self.root}")
        self.header = json.loads(header.read_text(encoding="utf-8"))
        if (self.header.get("format"), self.header.get("format_version")) != (
                STORE_FORMAT, STORE_VERSION):
            raise AssessmentError(f"{self.root}: not a version-{STORE_VERSION} store")
        self.dataset_id = self.header["dataset_id"]
        self.records: list[dict] = []
        self.by_id: dict[str, dict] = {}
        self.superseded_by: dict[str, str] = {}
        self._by_binding: dict[tuple, list[str]] = defaultdict(list)
        log = self.root / LOG
        if log.is_file():
            for n, line in enumerate(log.read_text(encoding="utf-8").splitlines(), 1):
                if line.strip():
                    try:
                        self._accept(json.loads(line))
                    except AssessmentError as exc:
                        raise AssessmentError(f"{log}:{n}: {exc}") from exc
        self.origin: dict[str, str] = {}
        origins = self.root / ORIGINS
        if origins.is_file():
            for n, line in enumerate(origins.read_text(encoding="utf-8").splitlines(), 1):
                if not line.strip():
                    continue
                entry = json.loads(line)
                aid, origin = entry.get("assessment_id"), entry.get("origin")
                if aid not in self.by_id or origin not in ORIGIN_VALUES or aid in self.origin:
                    raise AssessmentError(f"{origins}:{n}: invalid origin entry")
                self.origin[aid] = origin

    @classmethod
    def create(cls, root: Path | str, dataset_id: str, description: str = "") -> AssessmentStore:
        root = Path(root)
        header = root / HEADER
        if header.is_file():
            store = cls(root)
            if store.dataset_id != dataset_id:
                raise AssessmentError(f"{root}: store belongs to {store.dataset_id!r}")
            return store
        root.mkdir(parents=True, exist_ok=True)
        header.write_text(json.dumps({
            "format": STORE_FORMAT, "format_version": STORE_VERSION,
            "dataset_id": dataset_id, "description": description,
            "log": LOG, "record_fields": list(FIELDS), "statuses": list(STATUSES),
            "decision_kinds": list(KINDS), "context_dependencies": list(DEPENDENCIES),
            "transitions": {f"{a}->{b}": sorted(v) for (a, b), v in TRANSITIONS.items()},
        }, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        (root / LOG).touch()
        (root / ORIGINS).touch()
        return cls(root)

    # -- loading and validation --------------------------------------------
    def _accept(self, rec: dict) -> None:
        check_record(rec)
        rid = rec["assessment_id"]
        if rid in self.by_id:
            raise AssessmentError(f"{rid}: duplicate line")
        if rec["dataset_id"] != self.dataset_id:
            raise AssessmentError(f"{rid}: dataset {rec['dataset_id']!r} in a "
                                  f"{self.dataset_id!r} store")
        old_id = rec["supersedes"]
        if old_id is not None:
            old = self.by_id.get(old_id)
            if old is None:
                raise AssessmentError(f"{rid}: supersedes unknown {old_id}")
            if old_id in self.superseded_by:
                raise AssessmentError(f"{rid}: {old_id} is already superseded by "
                                      f"{self.superseded_by[old_id]} (no silent overwrite)")
            allowed = TRANSITIONS.get((old["status"], rec["status"]), set())
            if rec["action"] not in allowed:
                raise AssessmentError(f"{rid}: transition {old['status']} -> {rec['status']} "
                                      f"by {rec['action']!r} not permitted")
            if binding(old) != binding(rec):
                raise AssessmentError(f"{rid}: a new version must keep the binding")
            if rec["action"] in ("correct", "reject", "flag") and not rec["action_reason"]:
                raise AssessmentError(f"{rid}: {rec['action']} needs a reason")
            self.superseded_by[old_id] = rid
        self.records.append(rec)
        self.by_id[rid] = rec
        self._by_binding[binding(rec)].append(rid)

    def _append(self, rec: dict, origin: str) -> dict:
        """Add a version; ``origin`` is stated by the calling store method only."""
        if origin not in ORIGIN_VALUES:
            raise AssessmentError(f"unknown origin {origin!r}")
        if rec["assessment_id"] in self.by_id:
            return {"result": "duplicate", "assessment_id": rec["assessment_id"]}
        self._accept(rec)
        for name, line in ((LOG, rec), (ORIGINS, {"assessment_id": rec["assessment_id"],
                                                    "origin": origin})):
            with (self.root / name).open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(line, ensure_ascii=False, sort_keys=True) + "\n")
                stream.flush()
                os.fsync(stream.fileno())
        self.origin[rec["assessment_id"]] = origin
        return {"result": "added", "assessment_id": rec["assessment_id"]}

    def _append_action(self, rec: dict) -> dict:
        """Add a version written by a lifecycle action of this store."""
        return self._append(rec, origin="store_action")

    # -- approval eligibility -------------------------------------------------
    def origin_of(self, aid: str) -> str:
        """``store_action``, ``import`` or ``unrecorded`` (store without origins log)."""
        return self.origin.get(aid, "unrecorded")

    def eligibility(self, a: dict, legacy: bool = False) -> tuple[bool, str]:
        """Whether ``a`` may change a result as an approved decision, and why.

        ``legacy``: explicitly identified legacy reproduction
        (``evaluate`` ``legacy_reproduction``): a recorded approval counts as it
        was recorded historically (status ``approved``, reusable outcome), so
        historical figures are reproduced. Never for layers: a layer is a manual
        score correction and always needs an eligible approval.

        The one approval policy of every application path. Eligible only when
        all hold: current status ``approved`` with a reusable outcome; the
        version was written by a lifecycle action of this store (origin
        ``store_action``, recorded independently of the record's fields); its
        action records a human approval (``REVIEWED_APPROVALS``); and its
        approval passes ``score_corrections.validate_approval`` (human
        reviewer, ISO approval date, provenance). Reasons when not eligible:
        the status (``pending``, ``rejected``, ``needs_review``),
        ``invalid_outcome``, ``imported_unconfirmed``, ``origin_unrecorded``,
        ``not_a_reviewed_action`` or ``invalid_approval``.
        """
        if a["status"] != "approved":
            return False, a["status"]
        if a["approved_outcome"] not in REUSABLE_OUTCOMES:
            return False, "invalid_outcome"
        if legacy and not a["layer"]:
            return True, "legacy_recorded_approval"
        origin = self.origin_of(a["assessment_id"])
        if origin != "store_action":
            return False, "imported_unconfirmed" if origin == "import" else "origin_unrecorded"
        if a["action"] not in REVIEWED_APPROVALS:
            return False, "not_a_reviewed_action"
        try:
            sc.validate_approval(approval_record(a), a["assessment_id"])
        except sc.CorrectionError:
            return False, "invalid_approval"
        return True, "eligible"

    # -- queries -------------------------------------------------------------
    def status(self, aid: str) -> str:
        return "superseded" if aid in self.superseded_by else self.by_id[aid]["status"]

    def current(self) -> list[dict]:
        return [r for r in self.records if r["assessment_id"] not in self.superseded_by]

    def history(self, aid: str) -> list[dict]:
        """All versions of the assessment that contains ``aid``, oldest first."""
        first = self.by_id[aid]
        while first["supersedes"]:
            first = self.by_id[first["supersedes"]]
        chain = [first]
        while chain[-1]["assessment_id"] in self.superseded_by:
            chain.append(self.by_id[self.superseded_by[chain[-1]["assessment_id"]]])
        return chain

    def lookup(self, document_id: str, field: str, actual_fingerprint: str,
               unit: dict | None = None) -> list[dict]:
        key = (self.dataset_id, document_id, field, er.canonical(unit or FIELD_UNIT),
               actual_fingerprint)
        return [self.by_id[i] for i in self._by_binding.get(key, [])
                if i not in self.superseded_by]

    def log_fingerprint(self) -> str:
        log = self.root / LOG
        return er.fingerprint(log.read_text(encoding="utf-8")) if log.is_file() else ""

    def origins_fingerprint(self) -> str | None:
        """SHA-256 of the origins log (``None`` for a store without one)."""
        path = self.root / ORIGINS
        return er.fingerprint(path.read_text(encoding="utf-8")) if path.is_file() else None

    # -- import -------------------------------------------------------------
    def import_assessment(self, rec: dict) -> dict:
        """Add a root assessment (migration or proposal import).

        Returns ``{"result": added | duplicate | conflict | source_changed}``.
        Nothing is added on a conflict (a current approved decision with the
        same binding, reference, rules and context but another outcome) or when
        the same source key was imported before with different content.
        """
        check_record(rec)
        if rec["supersedes"] is not None or rec["action"] not in ROOT_ACTIONS:
            raise AssessmentError("import_assessment only adds root versions")
        if rec["assessment_id"] in self.by_id:
            return {"result": "duplicate", "assessment_id": rec["assessment_id"]}
        key = (rec["source"] or {}).get("key")
        if key:
            prior = [r for r in self.records if (r["source"] or {}).get("key") == key
                     and r["supersedes"] is None and r["layer"] == rec["layer"]]
            if prior:
                return {"result": "source_changed", "assessment_id": rec["assessment_id"],
                        "existing": [r["assessment_id"] for r in prior]}
        clash = self.conflicting(rec)
        if clash:
            return {"result": "conflict", "assessment_id": rec["assessment_id"],
                    "existing": [r["assessment_id"] for r in clash]}
        return self._append(rec, origin="import")

    def conflicting(self, rec: dict) -> list[dict]:
        """Current approved decisions that contradict ``rec`` in the same scope."""
        if rec["status"] != "approved":
            return []
        out = []
        for other in self.lookup(rec["document_id"], rec["field"], rec["actual"]["fingerprint"],
                                 rec["unit"]):
            if (other["status"] == "approved" and other["layer"] == rec["layer"]
                    and other["reference"]["fingerprint"] == rec["reference"]["fingerprint"]
                    and other["rules_fingerprint"] == rec["rules_fingerprint"]
                    and _contexts_overlap(other, rec)
                    and other["approved_outcome"] != rec["approved_outcome"]):
                out.append(other)
        return out

    def conflicts(self) -> list[dict]:
        """All pairs of current approved decisions that contradict each other."""
        seen, out = set(), []
        for rec in self.current():
            for other in self.conflicting(rec):
                pair = tuple(sorted((rec["assessment_id"], other["assessment_id"])))
                if pair not in seen:
                    seen.add(pair)
                    out.append({"assessments": list(pair), "document_id": rec["document_id"],
                                "field": rec["field"],
                                "outcomes": [self.by_id[p]["approved_outcome"] for p in pair]})
        return out

    # -- lifecycle actions ------------------------------------------------------
    def _successor(self, aid: str, **changes: object) -> dict:
        if aid not in self.by_id:
            raise AssessmentError(f"unknown assessment {aid}")
        if aid in self.superseded_by:
            raise AssessmentError(f"{aid} is superseded by {self.superseded_by[aid]}; act on "
                                  "the current version")
        base = copy.deepcopy(self.by_id[aid])
        base.pop("assessment_id")
        for k in ("rules_fingerprint", "context_fingerprint"):
            base.pop(k)
        base.update(supersedes=aid, **changes)
        return new_assessment(**base)

    def approve(self, aid: str, reviewer: dict, at: str, outcome: str | None = None,
                rationale: str | None = None) -> dict:
        """Explicit approval of a pending or flagged assessment.

        ``outcome`` defaults to the proposed outcome; an AI proposal becomes
        ``ai_proposal_human_approved`` (or ``human_decision`` if the reviewer
        changes the outcome).
        """
        old = self.by_id.get(aid) or {}
        final = outcome or old.get("proposed_outcome")
        if final not in REUSABLE_OUTCOMES:
            raise AssessmentError(f"{aid}: no valid outcome to approve ({final!r})")
        changed = final != old.get("proposed_outcome")
        kind = old.get("decision_kind")
        if kind == "ai_proposal":
            kind = "human_decision" if changed else "ai_proposal_human_approved"
        elif kind in (None, "unknown"):
            kind = "human_decision"
        return self._append_action(self._successor(
            aid, status="approved", approved_outcome=final, decision_kind=kind,
            reviewer=reviewer, created_at=at, approved_at=at, action="approve",
            action_reason="changed from proposal" if changed else None,
            rationale=rationale if rationale is not None else old.get("rationale")))

    def reject(self, aid: str, reviewer: dict, at: str, reason: str) -> dict:
        return self._append_action(self._successor(
            aid, status="rejected", approved_outcome=None, reviewer=reviewer, created_at=at,
            approved_at=None, action="reject", action_reason=reason))

    def correct(self, aid: str, outcome: str, reviewer: dict, at: str, reason: str) -> dict:
        """Replace an approved decision by a corrected approved decision."""
        if outcome not in REUSABLE_OUTCOMES:
            raise AssessmentError(f"invalid outcome {outcome!r}")
        return self._append_action(self._successor(
            aid, status="approved", approved_outcome=outcome, decision_kind="human_decision",
            reviewer=reviewer, created_at=at, approved_at=at, action="correct",
            action_reason=reason))

    def flag(self, aid: str, reviewer: dict, at: str, reason: str) -> dict:
        """Return an assessment to review (its outcome stops being applied)."""
        return self._append_action(self._successor(
            aid, status="needs_review", approved_outcome=None, reviewer=reviewer,
            created_at=at, approved_at=None, action="flag", action_reason=reason))

    def revise(self, aid: str, proposed_outcome: str, rationale: str, at: str,
               source: dict | None = None) -> dict:
        """Replace a pending proposal by a revised proposal (still pending)."""
        old = self.by_id[aid]
        return self._append_action(self._successor(
            aid, status="pending", proposed_outcome=proposed_outcome, rationale=rationale,
            created_at=at, action="revise", action_reason="revised proposal",
            source=source or old["source"]))

    def decide(self, template: dict, outcome: str, reviewer: dict, at: str,
               rationale: str) -> dict:
        """New human decision for a value that has no proposal (explicit action)."""
        if outcome not in REUSABLE_OUTCOMES:
            raise AssessmentError(f"invalid outcome {outcome!r}")
        base = {k: copy.deepcopy(template[k]) for k in
                ("dataset_id", "document_id", "field", "unit", "reference", "actual", "rules",
                 "context", "evidence", "runs")}
        rec = new_assessment(**base, status="approved", decision_kind="human_decision",
                             proposed_outcome=None, approved_outcome=outcome,
                             rationale=rationale, reviewer=reviewer, created_at=at,
                             approved_at=at, action="decide",
                             source={"kind": "review", "format": "review_decision"})
        clash = self.conflicting(rec)
        if clash:
            return {"result": "conflict", "assessment_id": rec["assessment_id"],
                    "existing": [r["assessment_id"] for r in clash]}
        return self._append_action(rec)

    def summary(self) -> dict:
        cur = self.current()
        return {
            "versions": len(self.records), "current": len(cur),
            "superseded": len(self.superseded_by),
            "current_by_status": dict(Counter(r["status"] for r in cur)),
            "current_by_kind": dict(Counter(f"{r['status']}/{r['decision_kind']}" for r in cur)),
            "current_by_context_dependency": dict(Counter(r["context"]["dependency"]
                                                          for r in cur)),
            "layers": dict(Counter(r["layer"] for r in cur if r["layer"])),
            "incomplete_provenance": sum(bool(r["provenance_gaps"]) for r in cur),
            "conflicts": len(self.conflicts()),
        }


def _contexts_overlap(a: dict, b: dict) -> bool:
    """Could both decisions apply to one slot? (conservative: yes unless the
    inputs are known and different for input-bound decisions)."""
    if "none" in (a["context"]["dependency"], b["context"]["dependency"]):
        return True
    ia, ib = a["context"].get("input"), b["context"].get("input")
    if not ia or not ib:
        return True
    return ia.get("input_sha256") == ib.get("input_sha256")


# --------------------------------------------------------------------------
# Compatibility and reuse
# --------------------------------------------------------------------------

def compatibility(assessment: dict, query: dict) -> tuple[str, list[str]]:
    """Can ``assessment`` be applied to a slot? -> (verdict, reasons).

    ``query``: {"reference_fingerprint", "rules_fingerprint", "rules",
    "context": {"input_sha256", "truncated"} or None} of the slot (binding
    already equal). Verdicts: ``compatible``, ``incompatible`` (a relevant
    fact changed) or ``uncertain`` (not enough information; never reused).
    """
    ref = assessment["reference"] or {}
    if not ref.get("fingerprint"):
        return "uncertain", ["assessment has no reference fingerprint"]
    if ref["fingerprint"] != query["reference_fingerprint"]:
        return "incompatible", ["reference value changed since the assessment"]
    if assessment["rules_fingerprint"] != query["rules_fingerprint"]:
        diff = sorted(k for k in set(assessment["rules"]) | set(query.get("rules") or {})
                      if assessment["rules"].get(k) != (query.get("rules") or {}).get(k))
        return "incompatible", [f"evaluation rules differ: {', '.join(diff) or 'unknown'}"]
    dep = assessment["context"]["dependency"]
    if dep == "none":
        return "compatible", ["decision does not depend on the input context"]
    made_on = assessment["context"].get("input")
    slot = query.get("context")
    if dep == "unknown" or not made_on:
        return "uncertain", ["input context of the decision unknown"]
    if not slot or not slot.get("input_sha256"):
        return "uncertain", ["input context of the slot unknown"]
    if slot["input_sha256"] == made_on.get("input_sha256"):
        return "compatible", ["same input as the decision"]
    if dep == "input_truncation":
        if made_on.get("truncated") is None or slot.get("truncated") is None:
            return "uncertain", ["truncation state unknown"]
        if made_on["truncated"] is False and slot["truncated"] is False:
            return "compatible", [("decision depends only on the input cut-off; "
                                   "neither input is truncated")]
        return "incompatible", [("decision depends on the input cut-off; the inputs differ "
                                 "and at least one is truncated")]
    return "incompatible", ["decision depends on the exact input; the input differs"]


def slot_query(rec: dict) -> dict:
    b = rec["details"]["binding"]
    return {"reference_fingerprint": b["reference_fingerprint"],
            "rules_fingerprint": b["rules_fingerprint"], "rules": b["rules"],
            "context": b["context"]}


def _is_value_review(a: dict) -> bool:
    return (a["item_decisions"] or {}).get("kind") == "value_review"


class StoreResolver:
    """Resolve semantic slots of extraction records from an assessment store.

    For a slot whose matcher status needs a semantic decision:
    1. exactly one compatible current *eligible* approved outcome
       (``AssessmentStore.eligibility``) -> reused; several different ones ->
       conflict (unresolved, reported);
    2. otherwise a compatible *pending* proposal -> pending (never an outcome);
    3. otherwise unresolved (``unconfirmed_approval`` when only approvals that
       are not eligible, e.g. unconfirmed imports, match); candidates are
       listed with their reasons so the slot goes back to the review queue.
    Layer assessments are ignored here (see ``layer_records``).
    """

    def __init__(self, store: AssessmentStore, legacy: bool = False):
        self.store = store
        self.legacy = legacy

    def __call__(self, rec: dict) -> None:
        b = rec["details"]["binding"]
        query = slot_query(rec)
        candidates, approved, pending, unconfirmed = [], [], [], []
        for a in self.store.lookup(rec["document_id"], rec["unit"]["field"],
                                   b["actual_fingerprint"]):
            if a["layer"] or _is_value_review(a):
                continue
            verdict, reasons = compatibility(a, query)
            eligible, why = self.store.eligibility(a, self.legacy)
            candidates.append({"assessment_id": a["assessment_id"], "status": a["status"],
                               "decision_kind": a["decision_kind"], "verdict": verdict,
                               "reasons": reasons, "eligibility": why})
            if verdict != "compatible":
                continue
            if eligible:
                approved.append(a)
            elif a["status"] == "approved":
                unconfirmed.append(a)
            elif a["status"] == "pending" and a["proposed_outcome"] in REUSABLE_OUTCOMES:
                pending.append(a)
        res = {"candidates": candidates}
        outcomes = {a["approved_outcome"] for a in approved}
        if len(outcomes) == 1:
            a = approved[0]
            res.update(verdict="reused", assessment_id=a["assessment_id"],
                       duplicates=[x["assessment_id"] for x in approved[1:]])
            rec.update(outcome=a["approved_outcome"], outcome_basis="approved_assessment",
                       assessment=_assessment_view(a, "approved"))
        elif outcomes:
            res.update(verdict="conflict",
                       conflicting=[x["assessment_id"] for x in approved])
            rec.update(outcome=None, outcome_basis="unresolved")
        elif pending:
            proposed = {a["proposed_outcome"] for a in pending}
            a = pending[0]
            res.update(verdict="pending" if len(proposed) == 1 else "conflicting_proposals",
                       assessment_id=a["assessment_id"])
            view = _assessment_view(a, "pending")
            if len(proposed) > 1:
                view["proposed_outcome"] = None
            rec.update(outcome=None, outcome_basis="pending_assessment", assessment=view)
        else:
            res["verdict"] = ("unconfirmed_approval" if unconfirmed else
                              "returned_to_review" if candidates else "no_assessment")
            rec.update(outcome=None, outcome_basis="unresolved")
        rec["details"]["assessment_resolution"] = res


def _assessment_view(a: dict, status: str) -> dict:
    return {"status": status, "source": (a["source"] or {}).get("file"),
            "proposed_outcome": a["proposed_outcome"] if status == "pending" else None,
            "provenance": {"assessment_id": a["assessment_id"],
                           "decision_kind": a["decision_kind"], "reviewer": a["reviewer"],
                           "approved_at": a["approved_at"],
                           "context_dependency": a["context"]["dependency"]}}


def layer_correction(store: AssessmentStore, a: dict) -> dict:
    """A layer assessment as a manual score correction (``score_corrections``).

    Same policy as every other path (``AssessmentStore.eligibility``), plus
    the correction checks (reason, outcome). Approval metadata that arrived
    with an imported version is a claim, not an authenticated human approval.
    Raises ``score_corrections.CorrectionError``.
    """
    where = f"store layer {a['layer']!r} {a['assessment_id']}"
    eligible, why = store.eligibility(a)
    if not eligible:
        raise sc.CorrectionError(f"{where}: not eligible ({why})")
    return sc.validate({
        "match": {"document_id": a["document_id"], "field": a["field"]},
        "to": a["approved_outcome"],
        "reason": a["action_reason"] or a["rationale"],
        "assessment": approval_record(a),
    }, where)


def layer_records(records: list[dict], store: AssessmentStore, name: str) -> tuple[list, int]:
    """Copies of ``records`` with the store assessments of layer ``name`` applied.

    A layer assessment is a manual score correction. It replaces the outcome of
    a resolved, compatible slot only when ``layer_correction`` accepts it: the
    store's approval policy (``AssessmentStore.eligibility``) plus the
    correction checks. Every other layer assessment is never applied and is
    counted in ``layer_records.not_applied`` (reason -> count, the reasons of
    ``eligibility`` or ``invalid_correction``). Stored records are not
    modified. Returns (records, applied count).
    """
    out, applied = copy.deepcopy(records), 0
    layer_records.not_applied = Counter()
    for rec in out:
        b = rec["details"].get("binding")
        if not b or rec["outcome"] is None:
            continue
        for a in store.lookup(rec["document_id"], rec["unit"]["field"],
                              b["actual_fingerprint"]):
            if a["layer"] != name or compatibility(a, slot_query(rec))[0] != "compatible":
                continue
            eligible, why = store.eligibility(a)
            try:
                correction = layer_correction(store, a)
            except sc.CorrectionError:
                layer_records.not_applied[why if not eligible else "invalid_correction"] += 1
                continue
            to = correction["to"]
            rec["details"].setdefault("layers", []).append(
                {"layer": name, "assessment_id": a["assessment_id"], "status": a["status"],
                 "from": rec["outcome"], "to": to,
                 "assessment": sc.provenance(correction)})
            rec["outcome"] = to
            applied += 1
            break
    return out, applied


def _matcher_review(a: dict) -> dict:
    """A stored value review in the format ``matching.compare_field`` applies."""
    review = {"status": a["approved_outcome"],
              "reviewed_expected_value": a["reference"]["value"],
              "reviewed_actual_value": a["actual"]["value"]}
    for key in ("matches", "approved_actual_variants"):
        if key in a["item_decisions"]:
            review[key] = a["item_decisions"][key]
    review["note"] = a["rationale"]
    return review


def value_reviews(store: AssessmentStore, document_id: str, legacy: bool = False) -> dict:
    """Bound value reviews of a document in the format ``matching`` applies.

    Historical S4 behaviour (``value_reviews: "store"``): only the matcher's own
    binding (unchanged reference value) is checked, not the rules or the input
    context. Kept for reproducing S4 figures; ``ValueReviewGate`` is the checked
    path. The approval policy is the same as everywhere: only eligible
    approvals (``AssessmentStore.eligibility``) apply.
    """
    out = {}
    for a in store.current():
        if a["document_id"] != document_id or not _is_value_review(a) \
                or not store.eligibility(a, legacy)[0]:
            continue
        out[a["field"]] = _matcher_review(a)
    return out


# --------------------------------------------------------------------------
# Value reviews through the compatibility check (S5)
# --------------------------------------------------------------------------

VALUE_REVIEW_MODES = {
    "checked": "store value reviews applied only after the structured compatibility "
               "check (reference value, evaluation rules, input context, approval) and "
               "only to identical normalised values or list items",
    "store": "HISTORICAL S4 binding: store value reviews applied by the matcher's own "
             "reference binding without the rules and context check (reproduction only)",
    "dataset": "HISTORICAL S3 binding: review files of the dataset applied by the "
               "matcher's own reference binding (reproduction only)",
}


class ValueReviewGate:
    """Decide per extraction slot which stored value review the matcher may use.

    A value review records an approved outcome for one reviewed (reference,
    actual) value pair, optionally with approved alternative wordings and
    one-to-one list item pairs. It reaches the matcher only when

    1. it is the only *eligible* approved (``AssessmentStore.eligibility``),
       current, non-layer value review of the (document, field);
    2. its rule set is one of ``accepted_rules`` (declared per evaluation
       configuration) and every other rule (matching version, field type,
       matching kind, scope) equals the slot's rules;
    3. ``compatibility`` accepts the reference value and the input context.

    The matcher then applies it only to identical normalised values: the
    reviewed actual value, approved variants (``correct`` reviews only) and
    identical list items. Nothing is inferred from rationales; missing
    provenance (reviewer, decision kind) is carried into the slot as recorded,
    never filled in. ``scope`` in the resolution says what may apply:
    ``exact_value`` (the slot's value is the reviewed value) or ``value_items``
    (another value: only approved variants and identical list items).
    """

    def __init__(self, store: AssessmentStore, accepted_rules: list[str] | None,
                 legacy: bool = False):
        self.store = store
        self.legacy = legacy
        self.accepted_rules = sorted(set(accepted_rules or []))
        self._by_field: dict[tuple, list[dict]] = defaultdict(list)
        for a in store.current():
            if _is_value_review(a) and not a["layer"]:
                self._by_field[(a["document_id"], a["field"])].append(a)

    def query(self, a: dict, rec: dict) -> dict | None:
        """The slot's query under the value review's rule set (None: not accepted)."""
        label = (a["rules"] or {}).get("assessment_rules")
        if label not in self.accepted_rules:
            return None
        b = rec["details"]["binding"]
        rules = {**b["rules"], "assessment_rules": label}
        return {"reference_fingerprint": b["reference_fingerprint"],
                "rules_fingerprint": er.fingerprint(rules), "rules": rules,
                "context": b["context"]}

    def __call__(self, rec: dict) -> dict:
        """Matcher review for the slot ({} if none applies); records the decision
        in ``rec["details"]["value_review_resolution"]``."""
        found = self._by_field.get((rec["document_id"], rec["unit"]["field"]), [])
        if not found:
            return {}
        candidates, usable = [], []
        for a in sorted(found, key=lambda x: x["assessment_id"]):
            eligible, why = self.store.eligibility(a, self.legacy)
            if not eligible:
                verdict, reasons = "not_approved", [f"status {a['status']}", why]
            else:
                query = self.query(a, rec)
                if query is None:
                    verdict, reasons = "incompatible", [
                        (f"rule set {a['rules'].get('assessment_rules')!r} not accepted "
                         f"for value reviews (accepted: {self.accepted_rules})")]
                else:
                    verdict, reasons = compatibility(a, query)
            candidates.append({"assessment_id": a["assessment_id"], "verdict": verdict,
                               "reasons": reasons, "decision_kind": a["decision_kind"],
                               "provenance_gaps": a["provenance_gaps"]})
            if verdict == "compatible":
                usable.append(a)
        res: dict = {"candidates": candidates}
        if len(usable) > 1:
            res.update(verdict="conflict", applied=None)
            review = {}
        elif usable:
            a = usable[0]
            exact = a["actual"]["fingerprint"] == rec["details"]["binding"]["actual_fingerprint"]
            res.update(verdict="applied", applied=a["assessment_id"],
                       scope="exact_value" if exact else "value_items")
            review = _matcher_review(a)
        else:
            res.update(verdict="not_applied", applied=None)
            review = {}
        rec["details"]["value_review_resolution"] = res
        return review
