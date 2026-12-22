"""Generic evaluation runners: classifier, extractor, OCR, end to end (#518, S6).

One runner for every component. The dataset, cohort, documents, input variant,
model, component configuration, repetitions, output location and retry policy
come from a JSON *run configuration* (see ``normalise_config``); nothing about
a particular dataset is hardcoded here. The dataset is read through
``dataset_spec`` (S2): eligibility, cohorts, text inputs, references.

Execution is separate from evaluation. A run writes the raw responses and the
attempt history in the layouts the S3 evaluators already read, so saved runs
are evaluated without any model request and without dataset-specific
adapters:

- ``classifier``: ``plan.json``, ``inputs/``, ``config/``,
  ``attempts/<doc>_r<rep>_a<n>/{request,raw_response,result}.json`` and
  ``status.csv`` (``run_classifier_batch`` format; ``eval_classification``).
- ``extractor``: ``attempts/<doc>_r<rep>_a<n>/{run,response,raw_response,
  request}.json`` and ``status.csv`` (``eval_extraction.select_runs``).
- ``ocr``: ``pages/<doc>/p<nn>_a<k>.json``, ``document_text/`` and
  ``status.csv`` (``run_ocr_batch`` format; ``eval_ocr``).
- ``end_to_end``: see ``eval_e2e``; readable by both evaluators above.

Common to every run (format ``bescheidcheck-evaluation-execution``):

- ``plan.json``: configuration, dataset and reference fingerprints, document
  and input fingerprints, model identity and parameters, component
  fingerprint (prompt, schema, code, configuration), code version, runtime,
  retry policy, execution fingerprint.
- ``attempts.jsonl``: append-only log, one ``start`` and one ``end`` event per
  attempt. A ``start`` without ``end`` is an *interrupted* attempt; resume
  closes it as such (technical, ambiguous) and never reuses its folder.
- ``.lock``: prevents two processes from executing the same run.

Retry policy (``DEFAULT_RETRY``): content outcomes (predictions, invalid
outputs, production rejections) are final and never retried. A technical
failure is retried only within bounded allowances: ``unsent`` failures
(request demonstrably not sent, see ``eval_llm_trace``) use
``max_unsent_retries`` and never consume ``max_response_retries``, which
covers ambiguous timeouts, interrupted connections and received error
replies. Slot and run time limits bound every loop.

Resume (``--resume``): successful attempts are never repeated; the plan is
recomputed and compared with the stored plan (configuration, component
fingerprint, dataset and input fingerprints); any difference refuses the
resume with the list of differences.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import hashlib
import json
import os
import platform
import socket
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlparse

import classifier_baseline_analysis as cba
import dataset_spec
import eval_llm_trace as trace
import eval_results as er
import run_classifier_batch as rcb
import run_extractor as rx
import run_ocr_batch as rob

FORMAT = "bescheidcheck-evaluation-execution"
FORMAT_VERSION = 1
COMPONENTS = ("classifier", "extractor", "ocr", "end_to_end")
FOLDERS = {"classifier": "classifier_batches", "extractor": "batches",
           "ocr": "ocr_batches", "end_to_end": "e2e_batches"}
DEFAULT_RETRY = {"max_unsent_retries": 3, "unsent_backoff_s": 5.0,
                 "max_response_retries": 1, "max_slot_seconds": 1800.0,
                 "max_run_seconds": None}
RETRY_BOUNDS = {"max_unsent_retries": 10, "max_response_retries": 3,
                "unsent_backoff_s": 600.0}
PRODUCTION_MODEL_PARAMETERS = {"temperature": 0}
CONFIG_KEYS = ("dataset", "component", "cohort", "documents", "input", "model",
               "document_type_source", "component_configuration", "repetitions",
               "output", "retry", "preflight", "label", "purpose")
# Configuration keys whose change makes a resume incompatible.
RESUME_KEYS = ("component", "cohort", "documents", "input", "model", "document_type_source",
               "component_configuration", "repetitions")
EXTRACTOR_STATUS = ["document_id", "experiment", "repetition", "status", "run_dir", "error",
                    "attempt", "transport", "started_at", "finished_at", "duration_s"]
CODE_FILES = ("eval_runner.py", "eval_llm_trace.py", "eval_e2e.py", "run_classifier_batch.py",
              "run_extractor.py", "run_ocr_batch.py", "dataset_spec.py")


class ConfigError(ValueError):
    pass


class ResumeError(ValueError):
    pass


def now() -> str:
    return datetime.now(UTC).isoformat()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

def normalise_config(raw: dict, base: Path | None = None) -> dict:
    """Fill defaults and validate a run configuration (no dataset access).

    Keys: ``dataset`` (path; relative paths are resolved against ``base``, the
    project root for the CLI), ``component``, ``cohort`` (default: the
    component's cohort in dataset.json), ``documents`` (optional subset),
    ``input`` (``{"variant": <text input name>}``, ``{"variant": "ocr_batch",
    "batch": <id>}``; OCR: ``{"variant": "original" | "original_or_prepared"}``;
    end to end: ``{"variant": "original" | "prepared_copy"}``),
    ``model`` (``{"name": null | str, "parameters": {}}``),
    ``document_type_source`` (extractor: ``"reference"`` or
    ``{"predicted_from": <classifier run folder>, "slots": "all" |
    "misclassified"}``), ``component_configuration`` (end to end:
    ``region``, ``language``, optional ``extraction_enabled``: ``true`` /
    ``false`` overrides the production flag ``BESCHEID_EXTRACTION_ENABLED``
    for the run and is recorded; absent or ``null`` = as configured),
    ``repetitions``, ``output`` (``root``,
    ``execution_id``), ``retry`` (see ``DEFAULT_RETRY``), ``preflight``
    (resolve the LLM host before each attempt), ``label``, ``purpose``.
    """
    unknown = sorted(set(raw) - set(CONFIG_KEYS))
    errors = [f"unknown configuration keys: {', '.join(unknown)}"] if unknown else []
    cfg = {k: raw.get(k) for k in CONFIG_KEYS}
    if cfg["component"] not in COMPONENTS:
        errors.append(f"component must be one of {', '.join(COMPONENTS)}")
    if not cfg["dataset"]:
        errors.append("dataset is required")
    else:
        path = Path(cfg["dataset"])
        cfg["dataset"] = str((base / path) if base and not path.is_absolute() else path)
    comp = cfg["component"]
    default_input = {"ocr": {"variant": "original"},
                     "end_to_end": {"variant": "original"}}.get(comp)
    cfg["input"] = dict(cfg["input"] or default_input or {})
    if comp in ("classifier", "extractor") and not cfg["input"].get("variant"):
        cfg["input"]["variant"] = None  # the component's text input in dataset.json
    if comp == "ocr" and cfg["input"].get("variant") not in ("original", "original_or_prepared"):
        errors.append("ocr input variant must be 'original' or 'original_or_prepared'")
    if comp == "end_to_end" and cfg["input"].get("variant") not in ("original",
                                                                    "prepared_copy"):
        errors.append("end_to_end input variant must be 'original' or 'prepared_copy'")
    if cfg["input"].get("variant") == "ocr_batch" and not cfg["input"].get("batch"):
        errors.append("input variant 'ocr_batch' needs 'batch'")
    model = dict(cfg["model"] or {})
    model.setdefault("name", None)
    model.setdefault("parameters", {})
    extra = {k: v for k, v in model["parameters"].items()
             if PRODUCTION_MODEL_PARAMETERS.get(k, object()) != v}
    if extra:
        errors.append("model parameters other than the production values "
                      f"{PRODUCTION_MODEL_PARAMETERS} cannot be set through the production "
                      f"path: {sorted(extra)}")
    if comp == "ocr" and model["name"]:
        errors.append("the OCR component uses no language model")
    cfg["model"] = model
    dts = cfg["document_type_source"]
    if comp == "extractor":
        dts = dts or "reference"
        if dts != "reference" and not (isinstance(dts, dict) and dts.get("predicted_from")):
            errors.append("document_type_source must be 'reference' or "
                          "{'predicted_from': <classifier run>, 'slots': 'all'|'misclassified'}")
        elif isinstance(dts, dict):
            dts = {"predicted_from": dts["predicted_from"], "slots": dts.get("slots", "all")}
            if dts["slots"] not in ("all", "misclassified"):
                errors.append("document_type_source.slots must be 'all' or 'misclassified'")
    elif dts is not None:
        errors.append("document_type_source applies to the extractor only (end to end "
                      "always uses the production classification)")
    cfg["document_type_source"] = dts
    cc = dict(cfg["component_configuration"] or {})
    if comp == "end_to_end":
        cc.setdefault("language", "de")
        if not cc.get("region"):
            errors.append("end_to_end needs component_configuration.region")
        if cc.get("extraction_enabled") not in (None, True, False):
            errors.append("component_configuration.extraction_enabled must be true, false "
                          "or null (as configured in production)")
    cfg["component_configuration"] = cc
    reps = cfg["repetitions"] if cfg["repetitions"] is not None else 1
    if not isinstance(reps, int) or reps < 1 or reps > 20:
        errors.append("repetitions must be an integer between 1 and 20")
    if comp == "ocr" and reps != 1:
        errors.append("the OCR component runs once per document (repetitions must be 1)")
    cfg["repetitions"] = reps
    retry = {**DEFAULT_RETRY, **(cfg["retry"] or {})}
    for key, bound in RETRY_BOUNDS.items():
        value = retry[key]
        if not isinstance(value, (int, float)) or value < 0 or value > bound:
            errors.append(f"retry.{key} must be between 0 and {bound}")
    if not isinstance(retry["max_slot_seconds"], (int, float)) or retry["max_slot_seconds"] <= 0:
        errors.append("retry.max_slot_seconds must be positive")
    if retry["max_run_seconds"] is not None and retry["max_run_seconds"] <= 0:
        errors.append("retry.max_run_seconds must be positive or null")
    unknown_retry = sorted(set(retry) - set(DEFAULT_RETRY))
    if unknown_retry:
        errors.append(f"unknown retry keys: {', '.join(unknown_retry)}")
    cfg["retry"] = retry
    cfg["preflight"] = bool(cfg["preflight"]) if cfg["preflight"] is not None else \
        comp != "ocr"
    cfg["output"] = dict(cfg["output"] or {})
    if cfg["documents"] is not None and not (
            isinstance(cfg["documents"], list) and cfg["documents"]):
        errors.append("documents must be a non-empty list or null")
    if errors:
        raise ConfigError("; ".join(errors))
    return cfg


def dataset_mode(component: str) -> str:
    return {"classifier": "classifier", "extractor": "extractor", "ocr": "ocr",
            "end_to_end": "end_to_end"}[component]


def validate(cfg: dict, dataset: dataset_spec.Dataset) -> list[str]:
    """Dataset-level checks before any execution (errors only)."""
    errors = [str(d) for d in dataset_spec.validate(dataset, dataset_mode(cfg["component"]),
                                                    cfg["cohort"]) if d.level == "error"]
    variant = cfg["input"].get("variant")
    if cfg["component"] in ("classifier", "extractor") and variant not in (None, "ocr_batch"):
        try:
            dataset.text_input(variant)
        except KeyError as exc:
            errors.append(str(exc))
    if variant == "ocr_batch":
        batch = dataset.root / "runs" / FOLDERS["ocr"] / cfg["input"]["batch"]
        if not (batch / "plan.json").is_file():
            errors.append(f"OCR batch {cfg['input']['batch']} not found")
    if cfg["documents"]:
        unknown = sorted(set(cfg["documents"]) - set(dataset.documents))
        if unknown:
            errors.append(f"documents not in the dataset: {', '.join(unknown)}")
    dts = cfg["document_type_source"]
    if isinstance(dts, dict) and not (dataset.root / dts["predicted_from"] / "plan.json").is_file():
        errors.append(f"classifier run {dts['predicted_from']} not found")
    return errors


# --------------------------------------------------------------------------
# Metadata
# --------------------------------------------------------------------------

def runtime() -> dict:
    libs = {}
    for name in ("Django", "aiohttp", "pypdf"):
        libs[name] = rob._version(name)
    return {"python": platform.python_version(), "platform": platform.platform(),
            "libraries": libs}


def code_version() -> dict:
    pilot = Path(__file__).resolve().parent
    return {"evaluation_code_sha256": {f: rob.file_sha256(pilot / f) for f in CODE_FILES
                                       if (pilot / f).is_file()},
            **rx.git_state()}


def input_spec(cfg: dict, dataset: dataset_spec.Dataset) -> dict:
    """Recorded identity of the input variant."""
    comp, variant = cfg["component"], cfg["input"].get("variant")
    if comp in ("ocr", "end_to_end"):
        modified = variant == "prepared_copy"
        return {"variant": variant, "kind": "source_document",
                "modified_input": modified,
                "note": ("prepared copies are modified inputs: controlled evaluation only, "
                         "never a production processing of the original") if modified or
                variant == "original_or_prepared" else None}
    if variant == "ocr_batch":
        batch = dataset.root / "runs" / FOLDERS["ocr"] / cfg["input"]["batch"]
        plan = json.loads((batch / "plan.json").read_text(encoding="utf-8"))
        return {"variant": "ocr_batch", "kind": "ocr_output", "batch": cfg["input"]["batch"],
                "folder": str((batch / "document_text").relative_to(dataset.root)),
                "batch_plan_sha256": rob.file_sha256(batch / "plan.json"),
                "batch_created_at": plan.get("created_at")}
    name = variant or dataset.component(dataset_mode(comp)).get("text_input")
    spec = dataset.text_input(name)
    return {"variant": name, "kind": spec.get("kind"), "folder": spec["folder"],
            "independent_ground_truth": spec.get("independent_ground_truth")}


def input_path(spec: dict, dataset: dataset_spec.Dataset, doc_id: str) -> Path:
    return dataset.root / spec["folder"] / f"{doc_id}.txt"


# --------------------------------------------------------------------------
# Planning
# --------------------------------------------------------------------------

def _eligible(cfg: dict, dataset: dataset_spec.Dataset,
              spec: dict) -> tuple[list[str], list[dict]]:
    """Eligible document IDs for the component and input; skipped with reasons."""
    mode = dataset_mode(cfg["component"])
    eligible, skipped = dataset.eligibility(mode, cfg["cohort"])
    if cfg["component"] in ("classifier", "extractor"):
        # dataset.eligibility checks the component's default text input; the
        # chosen input variant decides instead.
        redo = [s["document_id"] for s in skipped if s["reason"].startswith("missing input")]
        skipped = [s for s in skipped if s["document_id"] not in redo]
        eligible = sorted(eligible + redo)
        out = []
        for doc_id in eligible:
            path = input_path(spec, dataset, doc_id)
            if not path.is_file() or not path.read_text(encoding="utf-8").strip():
                skipped.append({"document_id": doc_id,
                                "reason": f"missing input {path.relative_to(dataset.root)}"})
            else:
                out.append(doc_id)
        eligible = out
    if cfg["documents"]:
        skipped = [s for s in skipped if s["document_id"] in cfg["documents"]]
        eligible = [d for d in eligible if d in cfg["documents"]]
    return eligible, sorted(skipped, key=lambda s: s["document_id"])


def build_plan(cfg: dict, dataset: dataset_spec.Dataset, adapter) -> dict:
    """The complete plan (pure with respect to the outside world: no requests)."""
    spec = input_spec(cfg, dataset)
    eligible, skipped = _eligible(cfg, dataset, spec)
    documents, more_skipped = adapter.plan_documents(dataset, eligible, spec, cfg)
    skipped = sorted(skipped + more_skipped, key=lambda s: s["document_id"])
    fps = dataset.fingerprints()
    plan = {
        "format": FORMAT, "format_version": FORMAT_VERSION,
        "component": cfg["component"],
        "execution_mode": "end_to_end" if cfg["component"] == "end_to_end" else "component",
        "label": cfg["label"], "purpose": cfg["purpose"],
        "configuration": {k: cfg[k] for k in CONFIG_KEYS if k not in ("dataset", "output")},
        "dataset": {"path": _rel(Path(cfg["dataset"])), "dataset_id": fps["dataset_id"],
                    "version": fps["version"], "reference_version": fps["reference_version"],
                    "dataset_fingerprint": fps["dataset_fingerprint"],
                    "reference_fingerprint": fps["reference_fingerprint"]},
        "cohort": dataset.cohort_name(cfg["cohort"], dataset_mode(cfg["component"])),
        "input": spec, "input_variant": spec["variant"],
        "model": {"name": adapter.model_name(), "parameters": PRODUCTION_MODEL_PARAMETERS
                  if cfg["component"] != "ocr" else {},
                  "requested": cfg["model"]},
        "repetitions": cfg["repetitions"],
        "retry_policy": cfg["retry"],
        "documents": documents, "skipped": skipped,
        "planned_slots": len(documents) * cfg["repetitions"],
        "fingerprint": adapter.fingerprint(cfg, spec),
        "code_version": code_version(), "runtime": runtime(),
    }
    plan["input_manifest_sha256"] = sha256_text("\n".join(
        f"{d['document_id']} {d.get('input_sha256')}" for d in documents))
    plan["execution_fingerprint"] = er.fingerprint(_resume_view(plan))
    return plan


def _rel(path: Path) -> str:
    path = path.resolve()
    return str(path.relative_to(rx.PROJECT)) if path.is_relative_to(rx.PROJECT) else str(path)


def _resume_view(plan: dict) -> dict:
    """The parts of a plan that must not change between interruption and resume."""
    fp = {k: v for k, v in plan["fingerprint"].items() if k not in ("hardware",)}
    return {"configuration": {k: plan["configuration"].get(k) for k in RESUME_KEYS},
            "dataset": {k: plan["dataset"][k] for k in ("dataset_id", "dataset_fingerprint",
                                                         "reference_fingerprint")},
            "input": plan["input"],
            "documents": [{k: d.get(k) for k in ("document_id", "input_sha256",
                                                 "model_input_sha256", "slot_types",
                                                 "pages", "source_sha256")}
                          for d in plan["documents"]],
            "fingerprint": fp, "model": plan["model"]["name"]}


def resume_differences(stored: dict, current: dict) -> list[str]:
    a, b = _resume_view(stored), _resume_view(current)
    out = []
    for key in a:
        if a[key] != b[key]:
            if isinstance(a[key], dict):
                sub = sorted(k for k in set(a[key]) | set(b[key])
                             if a[key].get(k) != b[key].get(k))
                out.append(f"{key}: {', '.join(sub)}")
            elif key == "documents":
                da = {d["document_id"]: d for d in a[key]}
                db = {d["document_id"]: d for d in b[key]}
                changed = sorted(d for d in set(da) | set(db) if da.get(d) != db.get(d))
                out.append(f"documents/inputs changed: {', '.join(changed)}")
            else:
                out.append(key)
    return out


# --------------------------------------------------------------------------
# Attempt log, lock, status
# --------------------------------------------------------------------------

def read_log(root: Path) -> list[dict]:
    path = root / "attempts.jsonl"
    if not path.is_file():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                out.append({"event": "corrupt_line"})  # a torn final line after a crash
    return out


def append_log(root: Path, event: dict) -> None:
    with (root / "attempts.jsonl").open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({"time": now(), **event}, ensure_ascii=False) + "\n")
        stream.flush()
        os.fsync(stream.fileno())


class Lock:
    """Exclusive execution lock; a lock of a dead process is reported and replaced."""

    def __init__(self, root: Path):
        self.path = root / ".lock"

    def __enter__(self):
        for _ in range(2):
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                info = json.loads(self.path.read_text(encoding="utf-8") or "{}")
                if _alive(info.get("pid")) and info.get("host") == socket.gethostname():
                    raise ResumeError(f"run is being executed by process {info.get('pid')} "
                                      "(lock held)") from None
                append_log(self.path.parent, {"event": "stale_lock_removed", "lock": info})
                self.path.unlink()
                continue
            with os.fdopen(fd, "w") as stream:
                json.dump({"pid": os.getpid(), "host": socket.gethostname(),
                           "since": now()}, stream)
            return self
        raise ResumeError("could not acquire the execution lock")

    def __exit__(self, *exc):
        self.path.unlink(missing_ok=True)


def _alive(pid) -> bool:
    if not isinstance(pid, int):
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def slot_history(log: list[dict]) -> dict[tuple, dict]:
    """Per slot: attempts, final outcome, allowances used, open (interrupted) starts."""
    out: dict[tuple, dict] = {}
    open_starts: dict[tuple, dict] = {}
    for e in log:
        if e.get("event") not in ("start", "end"):
            continue
        key = (e["document_id"], e["repetition"])
        h = out.setdefault(key, {"attempts": [], "done": False, "unsent": 0, "response": 0,
                                 "interrupted": 0, "outcome": None})
        if e["event"] == "start":
            open_starts[(key, e["attempt"])] = e
            continue
        open_starts.pop((key, e["attempt"]), None)
        h["attempts"].append(e)
        h["outcome"] = e["outcome"]
        if not e["technical"]:
            h["done"] = True
        elif e.get("failure_class") == "unsent":
            h["unsent"] += 1
        else:
            h["response"] += 1
        if e["outcome"] == "interrupted":
            h["interrupted"] += 1
    for (key, attempt), e in open_starts.items():
        out[key]["open"] = out[key].get("open", []) + [attempt]
    return out


def inspect_run(root: Path) -> dict:
    """Completeness of a run (no execution): per-slot state and anomalies."""
    plan = json.loads((root / "plan.json").read_text(encoding="utf-8"))
    log = read_log(root)
    hist = slot_history(log)
    retry = plan["retry_policy"]
    states: dict[str, int] = {}
    slots = []
    for doc in plan["documents"]:
        for rep in range(1, plan["repetitions"] + 1):
            h = hist.get((doc["document_id"], rep))
            if h is None:
                state = "pending"
            elif h.get("open"):
                state = "interrupted"
            elif h["done"]:
                state = "done"
            elif h["response"] > retry["max_response_retries"] or \
                    h["unsent"] > retry["max_unsent_retries"]:
                state = "technical_failure_final"
            else:
                state = "technical_failure_retryable"
            states[state] = states.get(state, 0) + 1
            slots.append({"document_id": doc["document_id"], "repetition": rep,
                          "state": state, "attempts": len(h["attempts"]) if h else 0,
                          "outcome": h["outcome"] if h else None})
    logged = {e.get("dir") for e in log if e.get("event") in ("start", "end")}
    on_disk = {str(p.relative_to(root)) for p in (root / "attempts").glob("*")
               if p.is_dir()} if (root / "attempts").is_dir() else set()
    anomalies = [f"attempt folder without log entry: {d}" for d in sorted(on_disk - logged)]
    anomalies += [f"corrupt log line ({n})" for n in
                  [sum(e.get("event") == "corrupt_line" for e in log)] if n]
    complete = states.get("pending", 0) == 0 and states.get("interrupted", 0) == 0 and \
        states.get("technical_failure_retryable", 0) == 0
    return {"execution_id": plan["execution_id"], "component": plan["component"],
            "planned_slots": len(slots), "states": states, "complete": complete,
            "stopped": [e for e in log if e.get("event") == "stopped"][-1:] or None,
            "anomalies": anomalies, "slots": slots,
            "llm_requests": sum(e.get("llm_requests") or 0 for e in log
                                if e.get("event") == "end")}


# --------------------------------------------------------------------------
# Component adapters
# --------------------------------------------------------------------------

@dataclass
class AttemptResult:
    outcome: str            # component outcome (prediction, success, invalid_output, ...)
    technical: bool         # technical failure: retry policy applies
    failure_class: str | None = None   # eval_llm_trace class (or "no_llm")
    llm_requests: int = 0
    status_row: dict | None = None     # row for the component's status.csv
    details: dict = field(default_factory=dict)


class ClassifierAdapter:
    """Production classifier through ``run_classifier_batch`` (reused as is)."""

    status_file_fields = rcb.STATUS_FIELDS
    status_in_log = False  # run_classifier_batch.run_attempt writes status.csv itself

    def __init__(self, classifier: rcb.Classifier, model: str | None = None):
        self.classifier = classifier
        self.model = model
        self.last_trace: list[dict] = []
        take = classifier.take_trace

        def remember() -> list[dict]:
            self.last_trace = take()
            return self.last_trace

        classifier.take_trace = remember

    def model_name(self) -> str | None:
        return self.model or self.classifier.fingerprint.get("model")

    def fingerprint(self, cfg: dict, spec: dict) -> dict:
        return {**self.classifier.fingerprint, "model": self.model_name(),
                "input": {k: spec.get(k) for k in ("variant", "kind", "folder", "batch")},
                "execution_mode": "component"}

    def plan_documents(self, dataset, eligible, spec, cfg):
        docs, skipped = [], []
        for doc_id in eligible:
            ref_type = dataset.reference_type(doc_id)
            if ref_type not in self.classifier.allowed_types:
                skipped.append({"document_id": doc_id,
                                "reason": f"reference type {ref_type!r} not an allowed output"})
                continue
            path = input_path(spec, dataset, doc_id)
            source = path.read_text(encoding="utf-8")
            text, markers = rx.strip_page_markers(source)
            collapsed = " ".join(text.split())
            model_input = self.classifier.prepare_text(text)
            docs.append({
                "document_id": doc_id, "filename": dataset.documents[doc_id].filename,
                "reference_type": ref_type,
                "group": ("unsupported" if ref_type == dataset.unsupported_label
                          else "supported"),
                "input_path": str(path.relative_to(dataset.root)),
                "input_sha256": rx.sha256(source), "page_markers_removed": markers,
                "text_chars_before_limit": len(collapsed),
                "model_input_sha256": rx.sha256(model_input),
                "model_input_chars": len(model_input),
                "truncated": len(collapsed) > self.classifier.max_chars,
                "chars_cut": max(0, len(collapsed) - self.classifier.max_chars),
            })
        return docs, skipped

    def prepare(self, root: Path, dataset, plan: dict) -> None:
        (root / "config").mkdir(exist_ok=True)
        for name, content in self.classifier.config_files.items():
            if not (root / "config" / name).is_file():
                (root / "config" / name).write_text(content, encoding="utf-8")
        (root / "inputs").mkdir(exist_ok=True)
        for doc in plan["documents"]:
            target = root / "inputs" / f"{doc['document_id']}.txt"
            if not target.is_file():
                text, _ = rx.strip_page_markers(
                    (dataset.root / doc["input_path"]).read_text(encoding="utf-8"))
                target.write_text(self.classifier.prepare_text(text), encoding="utf-8")

    async def attempt(self, root, dataset, plan, doc, rep, n) -> AttemptResult:
        result = await rcb.run_attempt(root, dataset.root, doc, rep, n, self.classifier)
        calls = self.last_trace
        technical = result["outcome"] == "technical_failure"
        rows = rcb.read_status(root)
        return AttemptResult(result["outcome"], technical,
                             trace.failure_class(calls) if technical else None,
                             llm_requests=len(calls), status_row=rows[-1] if rows else None,
                             details={"dir": f"attempts/{doc['document_id']}_r{rep}_a{n}"})

    def recover(self, root: Path, start: dict) -> AttemptResult | None:
        path = root / start["dir"] / "result.json"
        if not path.is_file():
            return None
        result = json.loads(path.read_text(encoding="utf-8"))
        technical = result["outcome"] == "technical_failure"
        return AttemptResult(result["outcome"], technical, "unknown" if technical else None,
                             llm_requests=None, details={"dir": start["dir"]})

    def write_status(self, root: Path, row: dict) -> None:
        rcb.append_status(root, row)

    def status_rows(self, root: Path) -> list[dict]:
        return rcb.read_status(root)


class ExtractorAdapter:
    """Production extractor (``run_extractor.production_extractor``)."""

    status_file_fields = EXTRACTOR_STATUS
    status_in_log = True  # the status row is committed in the log first (see execute)

    def __init__(self, extractor: rx.Extractor, take_trace: Callable[[], list[dict]],
                 allowed_types: frozenset[str] | None = None):
        self.extractor = extractor
        self.take_trace = take_trace
        self.allowed_types = allowed_types

    def model_name(self) -> str | None:
        return self.extractor.model

    def fingerprint(self, cfg: dict, spec: dict) -> dict:
        return {**self.extractor.fingerprint, "model": self.extractor.model,
                "max_chars": self.extractor.max_chars,
                "input": {k: spec.get(k) for k in ("variant", "kind", "folder", "batch")},
                "document_type_source": cfg["document_type_source"],
                "execution_mode": "component"}

    def _predicted(self, dataset, cfg) -> dict[tuple, dict]:
        run = dataset.root / cfg["document_type_source"]["predicted_from"]
        plan = json.loads((run / "plan.json").read_text(encoding="utf-8"))
        slots = cba.build_slots(plan, cba.load_attempts(run))
        return {(s["document_id"], s["repetition"]): s for s in slots}

    def plan_documents(self, dataset, eligible, spec, cfg):
        dts = cfg["document_type_source"]
        predicted = self._predicted(dataset, cfg) if isinstance(dts, dict) else None
        docs, skipped = [], []
        for doc_id in eligible:
            ref_type = dataset.reference_type(doc_id)
            path = input_path(spec, dataset, doc_id)
            source = path.read_text(encoding="utf-8")
            text, markers = rx.strip_page_markers(source)
            prepared = self.extractor.prepare_text(text)
            slot_types = {}
            for rep in range(1, cfg["repetitions"] + 1):
                if predicted is None:
                    slot_types[str(rep)] = {"type": ref_type, "source": "reference"}
                    continue
                s = predicted.get((doc_id, rep))
                if s is None or not s["evaluated"]:
                    continue
                if dts["slots"] == "misclassified" and s["effective_label"] == ref_type:
                    continue
                slot_types[str(rep)] = {"type": s["effective_label"],
                                        "raw_label": s["raw_label"],
                                        "source": "classifier_prediction",
                                        "classifier_outcome": s["outcome"]}
            if not slot_types:
                skipped.append({"document_id": doc_id,
                                "reason": "no predicted type selected for any repetition"})
                continue
            bad = sorted({t["type"] for t in slot_types.values()
                          if self.allowed_types is not None
                          and t["type"] not in self.allowed_types})
            if bad:
                skipped.append({"document_id": doc_id,
                                "reason": f"document type {bad} not accepted by production"})
                continue
            docs.append({"document_id": doc_id, "reference_type": ref_type,
                         "input_path": str(path.relative_to(dataset.root)),
                         "input_sha256": rx.sha256(source), "page_markers_removed": markers,
                         "model_input_sha256": rx.sha256(prepared),
                         "model_input_chars": len(prepared),
                         "truncated": len(prepared) > self.extractor.max_chars,
                         "slot_types": slot_types})
        return docs, skipped

    def prepare(self, root, dataset, plan) -> None:
        self.dataset_root = dataset.root
        (root / "attempts").mkdir(exist_ok=True)

    def slot_reps(self, doc: dict) -> list[int]:
        return sorted(int(r) for r in doc["slot_types"])

    async def attempt(self, root, dataset, plan, doc, rep, n) -> AttemptResult:
        doc_id = doc["document_id"]
        folder = root / "attempts" / f"{doc_id}_r{rep}_a{n}"
        folder.mkdir(parents=True)
        source = (dataset.root / doc["input_path"]).read_text(encoding="utf-8")
        text, _ = rx.strip_page_markers(source)
        slot = doc["slot_types"][str(rep)]
        self.take_trace()
        started, t0 = now(), time.monotonic()
        raised = None
        try:
            extracted = await self.extractor.extract(document_text=text,
                                                     bescheid_type=slot["type"],
                                                     model=self.extractor.model)
        except Exception as exc:  # noqa: BLE001 - recorded as a technical failure
            extracted, raised = {}, {"type": type(exc).__name__, "message": str(exc)[:500]}
        duration = round(time.monotonic() - t0, 3)
        calls = [c for c in self.take_trace() if c.get("purpose") in ("extraction", "other")]
        failed = [c for c in calls if "error" in c]
        if raised or failed or not calls:
            outcome, technical = "technical_failure", True
            klass = trace.failure_class(calls) if failed else "unknown"
        elif not isinstance(extracted, dict) or not extracted:
            outcome, technical, klass = "invalid_output", False, None
        else:
            outcome, technical, klass = "success", False, None
        call = calls[-1] if calls else {}
        if call.get("request") is not None:
            rx.write_json(folder / "request.json", {"body": call["request"]})
        rx.write_json(folder / "raw_response.json", {
            "response": call.get("response"), "error": call.get("error"),
            "transport": call.get("transport"), "llm_duration_s": call.get("duration_s"),
            "calls_observed": len(calls)})
        rx.write_json(folder / "response.json", {
            "document_id": doc_id, "document_type": slot["type"],
            "extracted_data": extracted if isinstance(extracted, dict) else {}})
        error = ((raised or {}).get("message") or (call.get("error") or {}).get("message")
                 or ("no reply content usable" if outcome == "invalid_output" else None))
        meta = {
            "experiment": plan.get("label") or "generic", "document_id": doc_id,
            "execution_id": plan["execution_id"], "repetition": rep, "attempt": n,
            "started_at": started, "finished_at": now(), "duration_s": duration,
            "input_text_path": doc["input_path"], "input_text_sha256": doc["input_sha256"],
            "input_variant": plan["input_variant"],
            "model_input_sha256": doc["model_input_sha256"],
            "max_chars": self.extractor.max_chars, "truncated": doc["truncated"],
            "document_type": slot["type"],
            "document_type_source": ("supplied_verified_input" if slot["source"] == "reference"
                                     else "classifier_prediction"),
            "reference_type": doc["reference_type"], "model": self.extractor.model,
            **{k: v for k, v in self.extractor.fingerprint.items()},
            "execution_mode": "component",
            "extraction_status": ("success" if outcome == "success" else
                                  "invalid_output" if outcome == "invalid_output"
                                  else "technical_failure"),
            "extraction_error": error, "transport": klass, "calls_observed": len(calls),
        }
        rx.write_json(folder / "run.json", meta)
        row = {"document_id": doc_id, "experiment": meta["experiment"], "repetition": rep,
               "status": meta["extraction_status"],
               "run_dir": _run_dir(folder, dataset.root),
               "error": (error or "")[:300], "attempt": n, "transport": klass or "",
               "started_at": started, "finished_at": meta["finished_at"],
               "duration_s": duration}
        return AttemptResult(outcome, technical, klass, llm_requests=len(calls),
                             status_row=row, details={"dir": str(folder.relative_to(root))})

    def recover(self, root: Path, start: dict) -> AttemptResult | None:
        folder = root / start["dir"]
        if not (folder / "run.json").is_file():
            return None
        meta = json.loads((folder / "run.json").read_text(encoding="utf-8"))
        status = meta["extraction_status"]
        outcome = "success" if status == "success" else status
        technical = status == "technical_failure"
        row = {"document_id": meta["document_id"], "experiment": meta["experiment"],
               "repetition": meta["repetition"], "status": status,
               "run_dir": _run_dir(folder, self.dataset_root),
               "error": (meta.get("extraction_error") or "")[:300], "attempt": meta["attempt"],
               "transport": meta.get("transport") or "", "started_at": meta["started_at"],
               "finished_at": meta["finished_at"], "duration_s": meta["duration_s"]}
        return AttemptResult(outcome, technical, meta.get("transport") if technical else None,
                             llm_requests=meta.get("calls_observed"), status_row=row,
                             details={"dir": start["dir"]})

    def write_status(self, root: Path, row: dict) -> None:
        _append_csv(root / "status.csv", EXTRACTOR_STATUS, row)

    def status_rows(self, root: Path) -> list[dict]:
        return _read_csv(root / "status.csv")


class OcrAdapter:
    """Production OCR through ``run_ocr_batch`` (gate, split, convert, text)."""

    status_file_fields = rob.STATUS_FIELDS
    status_in_log = False  # page rows are written per page conversion

    def __init__(self, backend: rob.OcrBackend):
        self.backend = backend

    def model_name(self) -> None:
        return None

    def fingerprint(self, cfg: dict, spec: dict) -> dict:
        return {**self.backend.fingerprint, "input": {"variant": spec["variant"]},
                "execution_mode": "component"}

    def plan_documents(self, dataset, eligible, spec, cfg):
        docs, skipped = [], []
        for doc_id in eligible:
            d = dataset.documents[doc_id]
            original = dataset.root / d.source_path
            ext = original.suffix.lower()
            gate = rob.upload_gate(original, f"{doc_id}{ext}", self.backend)
            allowed = ext in self.backend.allowed_exts
            orig_src = rob._source(original, self.backend) if allowed else \
                {"total_pages": None, "is_pdf": False}
            entry = {"document_id": doc_id, "upload_name": f"{doc_id}{ext}",
                     "original_path": d.source_path,
                     "source_sha256": rob.file_sha256(original),
                     "original_sha256": rob.file_sha256(original),
                     "original_total_pages": orig_src["total_pages"], "upload_gate": gate}
            if gate["accepted"]:
                src, entry["variant"] = orig_src, "original_accepted"
            elif spec["variant"] == "original_or_prepared" and d.prepared_path:
                path = dataset.root / d.prepared_path
                src = rob._source(path, self.backend)
                entry["variant"] = "prepared_copy"
                entry["modified_input"] = True
                entry["prepared_upload_gate"] = rob.upload_gate(path, path.name, self.backend)
            else:
                entry.update(variant="rejected_no_processing", input_path=None, pages=[],
                             input_sha256=None)
                docs.append(entry)
                continue
            entry.update({
                "input_path": str(src["path"].relative_to(dataset.root)),
                "input_sha256": rob.file_sha256(src["path"]),
                "input_is_pdf": src["is_pdf"], "input_total_pages": src["total_pages"],
                "pages": list(range(1, src["processed_pages"] + 1)),
                "pages_beyond_limit": src["total_pages"] - src["processed_pages"]})
            docs.append(entry)
        return docs, skipped

    def prepare(self, root, dataset, plan) -> None:
        for sub in ("pages", "document_text"):
            (root / sub).mkdir(exist_ok=True)

    async def attempt(self, root, dataset, plan, doc, rep, n) -> AttemptResult:
        if not doc["pages"]:
            return AttemptResult("not_processed", False, details={
                "reason": "; ".join(doc["upload_gate"]["reasons"]) or "rejected"})
        rows = [r for r in rob.read_status(root) if r["document_id"] == doc["document_id"]]
        done = {int(r["page_no"]) for r in rows if r["status"] == "success"}
        pending = [p for p in doc["pages"] if p not in done]
        page_dir = root / "pages" / doc["document_id"]
        page_dir.mkdir(exist_ok=True)
        errors = 0
        import tempfile
        with tempfile.TemporaryDirectory(prefix="ocr-eval-", dir=root) as tmp:
            files = rob._page_files(doc, dataset.root, self.backend, tmp)
            for page_no in pending:
                k = max([int(r["attempt"]) for r in rows if int(r["page_no"]) == page_no]
                        + [int(f.stem.split("_a")[1]) for f in
                           page_dir.glob(f"p{page_no:02d}_a*.json")] + [0]) + 1
                record = {"document_id": doc["document_id"], "variant": doc["variant"],
                          "page_no": page_no, "attempt": k, "input_path": doc["input_path"],
                          "started_at": now()}
                t0 = time.monotonic()
                try:
                    page = await asyncio.to_thread(self.backend.convert_page, files[page_no],
                                                   page_no=page_no, max_num_pages=1)
                    record["duration_s"] = round(time.monotonic() - t0, 3)
                    record.update(rob._ocr_page_dict(page), status="success", error=None,
                                  fallback_html=not page.paragraphs,
                                  page_text=self.backend.extract_all_text([page]))
                except Exception as exc:  # noqa: BLE001 - technical failure, recorded
                    errors += 1
                    record["duration_s"] = round(time.monotonic() - t0, 3)
                    record.update(status="error", error=f"{type(exc).__name__}: {exc}",
                                  paragraphs=[], fallback_html=None, page_text="")
                record["finished_at"] = now()
                name = f"p{page_no:02d}_a{k}.json"
                rx.write_json(page_dir / name, record)
                rob.append_status(root, {
                    "document_id": doc["document_id"], "variant": doc["variant"],
                    "page_no": page_no, "attempt": k, "status": record["status"],
                    "paragraphs": len(record["paragraphs"]),
                    "fallback_html": record["fallback_html"],
                    "text_chars": len(record["page_text"]), "duration_s": record["duration_s"],
                    "record": f"pages/{doc['document_id']}/{name}",
                    "started_at": record["started_at"], "finished_at": record["finished_at"],
                    "error": record["error"] or ""})
        rob.write_document_text(root, doc, self.backend)
        return AttemptResult("technical_failure" if errors else "success", bool(errors),
                             "no_llm" if errors else None,
                             details={"pages_converted": len(pending) - errors,
                                      "pages_failed": errors})

    def write_status(self, root: Path, row: dict) -> None:  # rows are written per page
        pass

    def status_rows(self, root: Path) -> list[dict]:
        return rob.read_status(root)


def _run_dir(folder: Path, dataset_root: Path) -> str:
    """Run folder as ``eval_extraction`` resolves it (relative to the dataset root).

    Both paths are made absolute first: a run resumed with a relative root
    (``bceval resume runs/...``) must not record a path relative to the current
    directory, which ``eval_extraction`` would resolve against the dataset root.
    """
    folder = Path(os.path.abspath(folder))
    dataset_root = Path(os.path.abspath(dataset_root))
    return (str(folder.relative_to(dataset_root)) if folder.is_relative_to(dataset_root)
            else str(folder))


def _read_csv(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    with path.open(encoding="utf-8", newline="") as stream:
        return list(csv.DictReader(stream))


def _append_csv(path: Path, fields: list[str], row: dict) -> None:
    new = not path.is_file()
    with path.open("a", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields, extrasaction="ignore")
        if new:
            writer.writeheader()
        writer.writerow(row)


# --------------------------------------------------------------------------
# Production wiring
# --------------------------------------------------------------------------

def production_adapter(cfg: dict):
    """Adapter for the configured component with the unchanged production code."""
    comp, model = cfg["component"], cfg["model"]["name"]
    if comp == "classifier":
        classifier = rcb.production_classifier()
        take = trace.install()
        old = classifier.take_trace
        classifier.take_trace = lambda: (old(), take())[1]
        if model:
            base = classifier.classify

            async def classify(text: str) -> dict:
                from django.test import override_settings
                with override_settings(BESCHEID_CLASSIFICATION_MODEL=model):
                    return await base(text)

            classifier.classify = classify
        return ClassifierAdapter(classifier, model)
    if comp == "extractor":
        extractor = rx.production_extractor(model)
        from integreat_chat.bescheidcheck.services import classification
        return ExtractorAdapter(extractor, trace.install(),
                                frozenset(classification._TYPE_ALLOWLIST))
    if comp == "ocr":
        return OcrAdapter(rob.production_backend())
    import eval_e2e
    return eval_e2e.E2EAdapter(eval_e2e.production_backend(cfg))


def llm_host() -> str | None:
    from django.conf import settings
    return urlparse(getattr(settings, "LLM_SERVER", "") or "").hostname


def preflight(host: str | None) -> str | None:
    """Resolve the LLM host; return an error message if it cannot be resolved."""
    if not host:
        return None
    try:
        socket.getaddrinfo(host, None)
    except OSError as exc:
        return f"{type(exc).__name__}: {exc}"
    return None


def secret_values() -> list[str]:
    """Configured credentials that must never appear in an artifact (not printed)."""
    try:
        from django.conf import settings
        values = [getattr(settings, "LLM_API_KEY", None)]
    except Exception:  # noqa: BLE001 - Django not configured: nothing to check
        return []
    return [v for v in values if isinstance(v, str) and len(v) >= 8]


def check_no_secrets(root: Path, secrets: list[str]) -> list[str]:
    """Relative paths of artifacts containing a configured credential."""
    hits = []
    needles = [s.encode("utf-8") for s in secrets]
    for path in sorted(root.rglob("*")):
        if path.is_file() and any(n in path.read_bytes() for n in needles):
            hits.append(str(path.relative_to(root)))
    return hits


# --------------------------------------------------------------------------
# Execution
# --------------------------------------------------------------------------

def output_root(cfg: dict, dataset: dataset_spec.Dataset, execution_id: str) -> Path:
    root = cfg["output"].get("root")
    base = Path(root) if root else dataset.root / "runs" / FOLDERS[cfg["component"]]
    return base / execution_id


def create(cfg: dict, dataset: dataset_spec.Dataset, adapter) -> Path:
    """Validate, plan and write ``plan.json`` (no model requests)."""
    errors = validate(cfg, dataset)
    if errors:
        raise ConfigError("; ".join(errors))
    plan = build_plan(cfg, dataset, adapter)
    if not plan["documents"]:
        raise ConfigError("no eligible documents")
    execution_id = cfg["output"].get("execution_id") or (
        f"{cfg['component']}_" + datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ"))
    root = output_root(cfg, dataset, execution_id)
    root.mkdir(parents=True)
    plan = {"execution_id": execution_id, "created_at": now(), **plan,
            "batch_id": execution_id, "dataset_root": _rel(dataset.root)}
    if cfg["component"] == "classifier":
        plan["input_folder"] = plan["input"].get("folder")
        plan["max_attempts_per_slot"] = None
        plan["planned_requests"] = plan["planned_slots"]
    rx.write_json(root / "plan.json", plan)
    append_log(root, {"event": "created", "execution_fingerprint": plan["execution_fingerprint"]})
    return root


def check_resume(root: Path, dataset: dataset_spec.Dataset, adapter) -> dict:
    stored = json.loads((root / "plan.json").read_text(encoding="utf-8"))
    if stored.get("format") != FORMAT:
        raise ResumeError(f"{root}: not a generic runner execution (historical batch?)")
    cfg = normalise_config({**stored["configuration"], "dataset": str(dataset.root),
                            "output": {}})
    current = build_plan(cfg, dataset, adapter)
    diffs = resume_differences(stored, current)
    if diffs:
        raise ResumeError("configuration or inputs changed since planning; resume refused: "
                          + "; ".join(diffs))
    return stored


def _close_interrupted(root: Path, log: list[dict], adapter=None) -> tuple[int, int]:
    """Close every ``start`` without ``end``.

    An attempt whose result was completely written before the process stopped
    is *recovered* (its outcome is taken from its files, nothing is repeated);
    otherwise it is closed as ``interrupted`` (technical, ambiguous: the
    request may have been sent).
    """
    open_starts = {}
    for e in log:
        if e.get("event") == "start":
            open_starts[(e["document_id"], e["repetition"], e["attempt"])] = e
        elif e.get("event") == "end":
            open_starts.pop((e["document_id"], e["repetition"], e["attempt"]), None)
    recovered = 0
    for (doc, rep, n), e in sorted(open_starts.items()):
        res = adapter.recover(root, e) if adapter is not None and hasattr(adapter, "recover") \
            else None
        if res is not None:
            recovered += 1
            end = {"event": "end", "document_id": doc, "repetition": rep, "attempt": n,
                   "dir": e.get("dir"), "outcome": res.outcome, "technical": res.technical,
                   "failure_class": res.failure_class, "llm_requests": res.llm_requests,
                   "details": res.details, "recovered": True}
            if res.status_row:
                end["status_row"] = res.status_row
            append_log(root, end)
            continue
        append_log(root, {"event": "end", "document_id": doc, "repetition": rep, "attempt": n,
                          "dir": e.get("dir"), "outcome": "interrupted", "technical": True,
                          "failure_class": "interrupted", "llm_requests": None,
                          "note": "start without end: process stopped during the attempt; "
                                  "the request may have been sent"})
    return len(open_starts) - recovered, recovered


def _reconcile_status(root: Path, adapter, log: list[dict]) -> int:
    """Append status rows that were lost between the log commit and the status write."""
    if not getattr(adapter, "status_in_log", False):
        return 0
    have = {(r["document_id"], str(r["repetition"]), str(r.get("attempt")))
            for r in adapter.status_rows(root)}
    added = 0
    for e in log:
        row = e.get("status_row") if e.get("event") == "end" else None
        if row and (row["document_id"], str(row["repetition"]), str(row.get("attempt"))) \
                not in have:
            adapter.write_status(root, row)
            added += 1
    return added


async def execute(root: Path, dataset: dataset_spec.Dataset, adapter, *,
                  preflight_host: str | None = None,
                  sleep: Callable[[float], object] = asyncio.sleep,
                  clock: Callable[[], float] = time.monotonic,
                  log: Callable[[str], None] = print) -> dict:
    """Run every open slot within the retry policy; never repeat a finished slot."""
    plan = json.loads((root / "plan.json").read_text(encoding="utf-8"))
    policy = plan["retry_policy"]
    counts = {"attempts": 0, "llm_requests": 0, "done": 0, "skipped_done": 0,
              "technical_failures": 0, "technical_unsent": 0, "technical_response": 0,
              "exhausted": 0, "interrupted_closed": 0, "recovered": 0,
              "status_rows_recovered": 0}
    with Lock(root):
        entries = read_log(root)
        counts["interrupted_closed"], counts["recovered"] = _close_interrupted(
            root, entries, adapter)
        counts["status_rows_recovered"] = _reconcile_status(root, adapter, read_log(root))
        adapter.prepare(root, dataset, plan)
        append_log(root, {"event": "session_started", "pid": os.getpid()})
        run_start = clock()
        stopped = None
        for doc in plan["documents"]:
            reps = (adapter.slot_reps(doc) if hasattr(adapter, "slot_reps")
                    else range(1, plan["repetitions"] + 1))
            for rep in reps:
                h = slot_history(read_log(root)).get((doc["document_id"], rep), {
                    "attempts": [], "done": False, "unsent": 0, "response": 0})
                if h["done"]:
                    counts["skipped_done"] += 1
                    continue
                slot_start = clock()
                while True:
                    tried = len(h["attempts"])
                    if tried:
                        last = h["attempts"][-1]
                        if last.get("failure_class") == "unsent":
                            if h["unsent"] > policy["max_unsent_retries"]:
                                counts["exhausted"] += 1
                                break
                            await sleep(policy["unsent_backoff_s"])
                        elif h["response"] > policy["max_response_retries"]:
                            counts["exhausted"] += 1
                            break
                        if clock() - slot_start > policy["max_slot_seconds"]:
                            counts["exhausted"] += 1
                            break
                    if policy["max_run_seconds"] is not None and \
                            clock() - run_start > policy["max_run_seconds"]:
                        stopped = "run time limit reached"
                        break
                    if preflight_host:
                        problem = preflight(preflight_host)
                        if problem:
                            stopped = f"preflight: LLM host not resolvable ({problem})"
                            break
                    n = max([a["attempt"] for a in h["attempts"]] +
                            [e["attempt"] for e in read_log(root)
                             if e.get("event") == "start"
                             and e["document_id"] == doc["document_id"]
                             and e["repetition"] == rep] + [0]) + 1
                    folder = f"attempts/{doc['document_id']}_r{rep}_a{n}"
                    append_log(root, {"event": "start", "document_id": doc["document_id"],
                                      "repetition": rep, "attempt": n, "dir": folder})
                    res = await adapter.attempt(root, dataset, plan, doc, rep, n)
                    counts["attempts"] += 1
                    counts["llm_requests"] += res.llm_requests
                    end = {"event": "end", "document_id": doc["document_id"],
                           "repetition": rep, "attempt": n, "dir": folder,
                           "outcome": res.outcome, "technical": res.technical,
                           "failure_class": res.failure_class,
                           "llm_requests": res.llm_requests, "details": res.details}
                    if getattr(adapter, "status_in_log", False):
                        end["status_row"] = res.status_row
                    append_log(root, end)
                    if end.get("status_row"):
                        adapter.write_status(root, res.status_row)
                    log(f"{doc['document_id']} r{rep} a{n}: {res.outcome}"
                        + (f" ({res.failure_class})" if res.technical else ""))
                    h = slot_history(read_log(root))[(doc["document_id"], rep)]
                    if not res.technical:
                        counts["done"] += 1
                        break
                    counts["technical_failures"] += 1
                    if res.failure_class == "unsent":
                        counts["technical_unsent"] += 1
                    else:
                        counts["technical_response"] += 1
                if stopped:
                    break
            if stopped:
                break
        if stopped:
            append_log(root, {"event": "stopped", "reason": stopped})
            counts["stopped"] = stopped
        append_log(root, {"event": "session_finished", "counts": counts})
    secrets = secret_values()
    hits = check_no_secrets(root, secrets) if secrets else []
    if hits:
        raise RuntimeError(f"credential found in artifacts: {hits}")
    counts["credential_check"] = "passed" if secrets else "no credential configured"
    return counts


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def dry_run(cfg: dict, dataset: dataset_spec.Dataset, adapter) -> dict:
    """Validation and plan summary; nothing is written, no request is made."""
    errors = validate(cfg, dataset)
    if errors:
        return {"valid": False, "errors": errors}
    plan = build_plan(cfg, dataset, adapter)
    return {"valid": True, "component": plan["component"],
            "execution_mode": plan["execution_mode"], "dataset": plan["dataset"],
            "cohort": plan["cohort"], "input": plan["input"], "model": plan["model"],
            "documents": [d["document_id"] for d in plan["documents"]],
            "skipped": plan["skipped"], "planned_slots": plan["planned_slots"],
            "max_model_requests_without_retries": (
                0 if plan["component"] == "ocr" else plan["planned_slots"]
                * (2 if plan["component"] == "end_to_end" else 1)),
            "retry_policy": plan["retry_policy"],
            "execution_fingerprint": plan["execution_fingerprint"],
            "output": str(output_root(cfg, dataset, cfg["output"].get("execution_id")
                                      or "<new execution id>"))}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    offline_help = ("offline script (eval_offline): scripted model replies and OCR for "
                    "synthetic datasets; no model or OCR request")
    p = sub.add_parser("run", help="validate, plan and execute a new run")
    p.add_argument("--config", type=Path, required=True)
    p.add_argument("--dataset", type=Path,
                   help="dataset root; overrides the configuration's 'dataset'")
    p.add_argument("--dry-run", action="store_true",
                   help="validate and print the plan; write nothing, no requests")
    p.add_argument("--offline", type=Path, metavar="SCRIPT", help=offline_help)
    p = sub.add_parser("resume", help="resume an interrupted run")
    p.add_argument("root", type=Path)
    p.add_argument("--dataset", type=Path, help="dataset root (default: from plan.json)")
    p.add_argument("--offline", type=Path, metavar="SCRIPT",
                   help="required for, and only for, runs planned with --offline")
    p = sub.add_parser("status", help="completeness of a run (no execution)")
    p.add_argument("root", type=Path)
    args = parser.parse_args(argv)
    os.umask(0o077)
    if args.command == "status":
        json.dump(inspect_run(args.root), sys.stdout, ensure_ascii=False, indent=1)
        print()
        return 0
    offline = None
    if args.offline:
        import eval_offline
        offline = eval_offline.install(args.offline)  # before Django and the adapters
        try:
            return _main(args, offline)
        finally:
            eval_offline.uninstall()
    return _main(args, offline)


def _main(args: argparse.Namespace, offline: dict | None) -> int:
    if args.command == "run":
        # Relative paths in a configuration are relative to the project root.
        raw = json.loads(args.config.read_text(encoding="utf-8"))
        if args.dataset:
            raw["dataset"] = str(args.dataset.resolve())
        cfg = normalise_config(raw, rx.PROJECT)
        dataset = dataset_spec.load(cfg["dataset"])
        adapter = production_adapter(cfg)
        if args.dry_run:
            out = dry_run(cfg, dataset, adapter)
            if offline:
                out["offline"] = offline
            json.dump(out, sys.stdout, ensure_ascii=False, indent=1)
            print()
            return 0 if out["valid"] else 1
        root = create(cfg, dataset, adapter)
        if offline:
            plan = json.loads((root / "plan.json").read_text(encoding="utf-8"))
            plan["offline"] = offline  # recorded before any attempt; resume checks it
            (root / "plan.json").write_text(json.dumps(plan, ensure_ascii=False, indent=2)
                                            + "\n", encoding="utf-8")
        print(f"execution {root}", flush=True)
    else:
        plan = json.loads((args.root / "plan.json").read_text(encoding="utf-8"))
        stored = (plan.get("offline") or {}).get("sha256")
        if stored != (offline or {}).get("sha256"):
            raise ResumeError("resume refused: " + (
                "the run was planned with an offline script; resume with the same "
                "--offline script" if stored else
                "a run planned for real execution cannot be resumed with --offline"))
        dataset = dataset_spec.load(args.dataset or rx.PROJECT / plan["dataset"]["path"])
        cfg = normalise_config({**plan["configuration"], "dataset": str(dataset.root)})
        adapter = production_adapter(cfg)
        check_resume(args.root, dataset, adapter)
        root = args.root
    plan = json.loads((root / "plan.json").read_text(encoding="utf-8"))
    host = llm_host() if plan["configuration"]["preflight"] and \
        plan["component"] != "ocr" and not offline else None
    counts = asyncio.run(_execute_with_tmp(root, dataset, adapter, host))
    print(json.dumps({"execution": root.name, **counts}, indent=1))
    state = inspect_run(root)
    return 0 if state["complete"] else 2


async def _execute_with_tmp(root, dataset, adapter, host):
    """Temporary files of the production path stay inside the protected run folder."""
    import tempfile
    tmp = root / ".tmp"
    tmp.mkdir(exist_ok=True)
    old = tempfile.tempdir
    tempfile.tempdir = str(tmp)
    try:
        return await execute(root, dataset, adapter, preflight_host=host)
    finally:
        tempfile.tempdir = old


if __name__ == "__main__":
    sys.exit(main())
