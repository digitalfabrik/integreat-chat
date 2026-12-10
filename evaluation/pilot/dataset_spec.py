"""Machine-readable dataset description, loader and validator (#518, S2).

A dataset is a folder with a description file ``dataset.json`` next to the
existing structures (``manifest.csv``, ``expected/<id>.json``, the approval
queue CSV, text folders). All dataset-specific facts -- document IDs, labels,
fields, cohorts, unresolved references, acknowledged deviations -- live in the
description; this module contains no dataset-specific rules.

Reference conventions (unchanged from the existing E2 references):

- absent value: the field is present with ``null`` (scalar) or ``[]`` (list);
  ``false`` is a value, not absence;
- unannotated field: listed in ``scoring_exclusions.not_evaluated`` with a
  reason (never scored); a defined field that is simply missing from
  ``extracted_data`` is an error, because absence and "not annotated" would be
  indistinguishable;
- ``scoring_exclusions.extractor_only``: ``{field: {"items": [i, ...],
  "reason": ...}}`` (list items) or ``{field: {"reason": ...}}`` (whole field)
  -- excluded only when the extractor is scored on its effective input.

Diagnostics have four levels: ``error`` (prevents evaluation), ``warning``,
``permitted`` (explicitly allowed incompleteness: unannotated fields,
unresolved classification references, acknowledged deviations) and ``info``.

Usage:
  python dataset_spec.py validate <dataset> [--mode classifier] [--cohort NAME]
  python dataset_spec.py describe <dataset>
  python dataset_spec.py lock <dataset>        # record file fingerprints
"""
import argparse
import csv
import hashlib
import json
import sys
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

FORMAT = "bescheidcheck-evaluation-dataset"
FORMAT_VERSION = 1
DESCRIPTION = "dataset.json"
LOCK = "dataset.lock.json"
LEVELS = ("error", "warning", "permitted", "info")
MODES = ("structure", "classifier", "extractor", "ocr", "end_to_end")
COMPONENT_MODES = MODES[1:]
FIELD_TYPES = {"string", "list", "boolean", "date"}
MATCHING = {"exact", "free_text", "list", "date"}
DATE_FORMATS = ("%Y-%m-%d", "%d.%m.%Y", "%d/%m/%Y")
CLASSIFICATION_STATUS = {"resolved", "unresolved"}
REQUIRED = ("dataset_id", "version", "reference_version", "files", "manifest_columns",
            "approval", "labels", "fields")


class DatasetError(Exception):
    """The description cannot be loaded at all."""


@dataclass(frozen=True)
class Diagnostic:
    level: str
    code: str
    message: str
    document_id: str | None = None

    def __str__(self) -> str:
        where = f"[{self.document_id}] " if self.document_id else ""
        return f"{self.level.upper():9} {self.code:32} {where}{self.message}"


@dataclass
class Document:
    document_id: str
    filename: str
    source_path: str
    collection_type: str | None
    approval_row: dict | None
    reference_path: Path
    reference: dict | None = None
    reference_error: str | None = None
    prepared_path: str | None = None
    history: list[str] = field(default_factory=list)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _aggregate(files: dict[str, str]) -> str:
    return hashlib.sha256("".join(f"{k}\0{files[k]}\n" for k in sorted(files))
                          .encode("utf-8")).hexdigest()


def _read_csv(path: Path) -> list[dict]:
    with path.open(encoding="utf-8-sig", newline="") as stream:
        return list(csv.DictReader(stream))


class Dataset:
    """A loaded dataset description plus its documents (read-only)."""

    def __init__(self, root: Path, spec: dict):
        self.root = root
        self.spec = spec
        self.load_diagnostics: list[Diagnostic] = []
        self.documents: dict[str, Document] = {}

    # -- description accessors -------------------------------------------
    @property
    def dataset_id(self) -> str:
        return self.spec["dataset_id"]

    @property
    def fields(self) -> dict[str, dict]:
        return self.spec["fields"]

    @property
    def supported_labels(self) -> list[str]:
        return list(self.spec["labels"].get("supported", []))

    @property
    def unsupported_label(self) -> str | None:
        return self.spec["labels"].get("unsupported")

    @property
    def labels(self) -> set[str]:
        out = set(self.supported_labels)
        if self.unsupported_label:
            out.add(self.unsupported_label)
        return out

    def path(self, key: str) -> Path | None:
        rel = self.spec["files"].get(key)
        return self.root / rel if rel else None

    def text_input(self, name: str) -> dict:
        inputs = self.spec.get("text_inputs", {})
        if name not in inputs:
            raise KeyError(f"text input {name!r} not declared in {DESCRIPTION}")
        return inputs[name]

    def text_path(self, name: str, doc_id: str) -> Path:
        return self.root / self.text_input(name)["folder"] / f"{doc_id}.txt"

    def component(self, mode: str) -> dict:
        return self.spec.get("components", {}).get(mode, {})

    def classification_reference(self, doc_id: str) -> dict:
        return self.spec.get("classification_references", {}).get(
            doc_id, {"status": "resolved"})

    def cohort_name(self, name: str | None = None, mode: str | None = None) -> str | None:
        if name:
            return name
        if mode and self.component(mode).get("cohort"):
            return self.component(mode)["cohort"]
        return self.spec.get("default_cohort")

    def cohort_exclusions(self, name: str | None = None, mode: str | None = None) -> dict[str, str]:
        """Return {document_id: reason} excluded from the cohort (``{}`` if none)."""
        cohort = self.cohort_name(name, mode)
        if cohort is None:
            return {}
        cohorts = self.spec.get("cohorts", {})
        if cohort not in cohorts:
            raise KeyError(f"cohort {cohort!r} not declared in {DESCRIPTION}")
        return dict(cohorts[cohort].get("exclude", {}))

    # -- per-document state ----------------------------------------------
    def approval(self, doc_id: str) -> tuple[bool, str]:
        """(approved, reason) from the approval queue and the reference file."""
        cfg = self.spec["approval"]
        doc = self.documents.get(doc_id)
        row = doc.approval_row if doc else None
        if row is None:
            return False, "document not in the approval queue"
        status = row.get(cfg["status_column"], "").strip().casefold()
        if status != cfg["approved_status"].casefold():
            return False, f"{cfg['status_column']} is {row.get(cfg['status_column'])!r}"
        flag = cfg.get("flag_column")
        if flag and row.get(flag, "").strip().casefold() != cfg["flag_value"].casefold():
            return False, f"{flag} is not {cfg['flag_value']}"
        if not doc.reference_path.is_file():
            return False, "approved, but the reference file is missing"
        return True, "approved"

    def reference_type(self, doc_id: str) -> str | None:
        ref = self.documents[doc_id].reference or {}
        return (ref.get("classification") or {}).get("type")

    def provenance(self, doc_id: str) -> dict:
        doc = self.documents[doc_id]
        row = doc.approval_row or {}
        notes = (doc.reference or {}).get("annotation_notes")
        return {
            "reference": str(doc.reference_path.relative_to(self.root)),
            "reference_sha256": (sha256_file(doc.reference_path)
                                 if doc.reference_path.is_file() else None),
            "approval": {k: row.get(k) for k in self.spec["approval"].get(
                "provenance_columns", [])},
            "annotation_status": notes.get("status") if isinstance(notes, dict) else None,
            "history": doc.history,
            "classification_reference": self.classification_reference(doc_id),
        }

    # -- eligibility ----------------------------------------------------
    def eligibility(self, mode: str, cohort: str | None = None) -> tuple[list[str], list[dict]]:
        """Return (eligible document IDs, skipped [{document_id, reason}]) for a mode."""
        if mode not in COMPONENT_MODES:
            raise ValueError(f"unknown mode {mode!r}; choose from {', '.join(COMPONENT_MODES)}")
        comp = self.component(mode)
        excluded = self.cohort_exclusions(cohort, mode)
        eligible, skipped = [], []
        for doc_id in sorted(self.documents):
            reason = self._skip_reason(doc_id, mode, comp, excluded)
            if reason:
                skipped.append({"document_id": doc_id, "reason": reason})
            else:
                eligible.append(doc_id)
        return eligible, skipped

    def _skip_reason(self, doc_id: str, mode: str, comp: dict,
                     excluded: dict[str, str]) -> str | None:
        if doc_id in excluded:
            return excluded[doc_id]
        doc = self.documents[doc_id]
        if mode in ("ocr", "end_to_end"):
            if not (self.root / doc.source_path).is_file():
                return f"missing source document {doc.source_path}"
            if mode == "ocr":
                return None
        approved, reason = self.approval(doc_id)
        if not approved:
            return reason
        if doc.reference is None:
            return f"reference unreadable: {doc.reference_error}"
        if self.classification_reference(doc_id).get("status") == "unresolved":
            return "classification reference unresolved"
        ref_type = self.reference_type(doc_id)
        if ref_type not in self.labels:
            return f"reference type {ref_type!r} not in the label set"
        if mode in ("classifier", "extractor"):
            name = comp.get("text_input")
            path = self.text_path(name, doc_id)
            if not path.is_file() or not path.read_text(encoding="utf-8").strip():
                return f"missing input {path.relative_to(self.root)}"
        return None

    # -- fingerprints ---------------------------------------------------
    def fingerprint_files(self) -> tuple[dict[str, str], dict[str, str]]:
        """Return (dataset files, reference files) as {relative path: sha256}."""
        refs: dict[str, str] = {}
        data: dict[str, str] = {}

        def add(target: dict, path: Path) -> None:
            if path.is_file():
                target[str(path.relative_to(self.root))] = sha256_file(path)

        add(data, self.root / DESCRIPTION)
        add(data, self.path("manifest"))
        if self.path("prepared_documents"):
            add(data, self.path("prepared_documents"))
        for doc_id, doc in self.documents.items():
            add(data, self.root / doc.source_path)
            if doc.prepared_path:
                add(data, self.root / doc.prepared_path)
            for name in self.spec.get("text_inputs", {}):
                add(data, self.text_path(name, doc_id))
            add(refs, doc.reference_path)
            if self.path("value_reviews"):
                add(refs, self.path("value_reviews") / f"{doc_id}.json")
        add(refs, self.path("approval_queue"))
        for entry in self.spec.get("classification_references", {}).values():
            if entry.get("decision"):
                add(refs, self.root / entry["decision"])
        return data, refs

    def fingerprints(self) -> dict:
        data, refs = self.fingerprint_files()
        return {"dataset_id": self.dataset_id, "version": self.spec["version"],
                "reference_version": self.spec["reference_version"],
                "dataset_fingerprint": _aggregate({**data, **refs}),
                "reference_fingerprint": _aggregate(refs),
                "files": dict(sorted({**data, **refs}.items()))}


# --------------------------------------------------------------------------
# Loading
# --------------------------------------------------------------------------

def load(root: Path | str) -> Dataset:
    """Load ``<root>/dataset.json`` and the documents it describes.

    Raises DatasetError when the description itself is unusable; all other
    problems are recorded as diagnostics and reported by ``validate``.
    """
    root = Path(root).resolve()
    path = root / DESCRIPTION
    if not path.is_file():
        raise DatasetError(f"{path}: dataset description not found")
    try:
        spec = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise DatasetError(f"{path}: invalid JSON ({exc})") from exc
    if not isinstance(spec, dict):
        raise DatasetError(f"{path}: the description must be a JSON object")
    if spec.get("format") != FORMAT or spec.get("format_version") != FORMAT_VERSION:
        raise DatasetError(f"{path}: expected format {FORMAT!r} version {FORMAT_VERSION}, "
                           f"got {spec.get('format')!r} version {spec.get('format_version')!r}")
    missing = [k for k in REQUIRED if k not in spec]
    if missing:
        raise DatasetError(f"{path}: missing required keys: {', '.join(missing)}")
    for key in ("manifest", "references", "approval_queue"):
        if not spec["files"].get(key):
            raise DatasetError(f"{path}: files.{key} is required")
    ds = Dataset(root, spec)
    _load_documents(ds)
    return ds


def _load_documents(ds: Dataset) -> None:
    diag = ds.load_diagnostics
    cols = ds.spec["manifest_columns"]
    manifest = ds.path("manifest")
    if not manifest.is_file():
        diag.append(Diagnostic("error", "missing_file", f"manifest not found: {manifest.name}"))
        return
    rows = _read_csv(manifest)
    header = set(rows[0]) if rows else set()
    needed = {cols.get("document_id"), cols.get("filename")} - {None}
    if len(needed) < 2:
        diag.append(Diagnostic("error", "manifest_columns",
                               "manifest_columns.document_id and .filename are required"))
        return
    absent = sorted(c for c in {*needed, cols.get("source_path"), cols.get("collection_type")}
                    if c and c not in header)
    if absent:
        diag.append(Diagnostic("error", "manifest_columns",
                               f"manifest lacks columns: {', '.join(absent)}"))
        return
    approval = _approval_rows(ds)
    prepared = _prepared(ds)
    history_dir = ds.path("reference_history")
    seen: dict[str, int] = {}
    for line, row in enumerate(rows, start=2):
        doc_id = (row.get(cols["document_id"]) or "").strip()
        if not doc_id:
            diag.append(Diagnostic("error", "document_id_empty", f"manifest line {line}: empty ID"))
            continue
        if doc_id in seen:
            diag.append(Diagnostic("error", "document_id_duplicate",
                                   f"duplicate ID in manifest (lines {seen[doc_id]} and {line})",
                                   doc_id))
            continue
        seen[doc_id] = line
        filename = (row.get(cols["filename"]) or "").strip()
        source_dir = ds.spec["files"].get("source_documents", "documents")
        doc = Document(
            document_id=doc_id, filename=filename,
            source_path=f"{source_dir}/{filename}",
            collection_type=(row.get(cols["collection_type"]) if cols.get("collection_type")
                             else None),
            approval_row=approval.get(doc_id),
            reference_path=ds.path("references") / f"{doc_id}.json",
            prepared_path=prepared.get(doc_id),
            history=(sorted(p.name for p in history_dir.glob(f"{doc_id}.*"))
                     if history_dir and history_dir.is_dir() else []),
        )
        if doc.reference_path.is_file():
            try:
                doc.reference = json.loads(doc.reference_path.read_text(encoding="utf-8"))
            except json.JSONDecodeError as exc:
                doc.reference_error = f"invalid JSON ({exc})"
        ds.documents[doc_id] = doc
    for doc_id in sorted(set(approval) - set(ds.documents)):
        diag.append(Diagnostic("error", "approval_unknown_document",
                               "in the approval queue but not in the manifest", doc_id))


def _approval_rows(ds: Dataset) -> dict[str, dict]:
    cfg = ds.spec["approval"]
    path = ds.path("approval_queue")
    if not path.is_file():
        ds.load_diagnostics.append(Diagnostic("error", "missing_file",
                                              f"approval queue not found: {path.name}"))
        return {}
    rows = _read_csv(path)
    header = set(rows[0]) if rows else set()
    needed = {cfg.get("id_column"), cfg.get("status_column"), cfg.get("flag_column"),
              cfg.get("type_column")} - {None}
    if not {cfg.get("id_column"), cfg.get("status_column")} <= needed or not needed <= header:
        ds.load_diagnostics.append(Diagnostic(
            "error", "approval_columns",
            f"approval queue must contain {sorted(needed)}; found {sorted(header)}"))
        return {}
    out: dict[str, dict] = {}
    for row in rows:
        doc_id = row[cfg["id_column"]].strip()
        if doc_id in out:
            ds.load_diagnostics.append(Diagnostic("error", "approval_duplicate",
                                                  "duplicate row in the approval queue", doc_id))
        out[doc_id] = row
    return out


def _prepared(ds: Dataset) -> dict[str, str]:
    path = ds.path("prepared_documents")
    if not path:
        return {}
    if not path.is_file():
        ds.load_diagnostics.append(Diagnostic("error", "missing_file",
                                              f"prepared-documents list not found: {path.name}"))
        return {}
    out = {}
    for entry in json.loads(path.read_text(encoding="utf-8")):
        if entry.get("prepared"):
            out[entry["document_id"]] = entry["prepared"]
    return out


# --------------------------------------------------------------------------
# Validation
# --------------------------------------------------------------------------

def validate(dataset: Dataset | Path | str, mode: str = "structure",
             cohort: str | None = None, check_lock: bool = True) -> list[Diagnostic]:
    """Validate a dataset for a mode; returns all diagnostics (errors first)."""
    if mode not in MODES:
        raise ValueError(f"unknown mode {mode!r}; choose from {', '.join(MODES)}")
    try:
        ds = dataset if isinstance(dataset, Dataset) else load(dataset)
    except DatasetError as exc:
        return [Diagnostic("error", "description_invalid", str(exc))]
    out = list(ds.load_diagnostics)
    out += _check_description(ds)
    if not any(d.level == "error" for d in out):
        for doc_id in sorted(ds.documents):
            out += _check_document(ds, doc_id)
        out += _check_declarations(ds)
        if mode != "structure":
            out += _check_mode(ds, mode, cohort)
        if check_lock:
            out += _check_lock(ds)
    out = _apply_acknowledgements(ds, out)
    return sorted(out, key=lambda d: (LEVELS.index(d.level), d.document_id or "", d.code))


def _check_description(ds: Dataset) -> list[Diagnostic]:
    out = []
    for name, spec in ds.fields.items():
        if not isinstance(spec, dict) or spec.get("type") not in FIELD_TYPES:
            out.append(Diagnostic("error", "field_type",
                                  f"field {name!r}: type must be one of {sorted(FIELD_TYPES)}"))
        elif spec.get("matching") and spec["matching"] not in MATCHING:
            out.append(Diagnostic("error", "field_matching",
                                  f"field {name!r}: matching must be one of {sorted(MATCHING)}"))
    supported = ds.supported_labels
    if len(set(supported)) != len(supported) or not all(isinstance(x, str) and x
                                                        for x in supported):
        out.append(Diagnostic("error", "labels", "labels.supported must be unique non-empty "
                                                 "strings"))
    if ds.unsupported_label in set(supported):
        out.append(Diagnostic("error", "labels", "labels.unsupported must not be a supported "
                                                 "label"))
    for name, cfg in ds.spec.get("text_inputs", {}).items():
        folder = ds.root / cfg.get("folder", "")
        if not cfg.get("folder") or not folder.is_dir():
            out.append(Diagnostic("error", "text_input_missing",
                                  f"text input {name!r}: folder {cfg.get('folder')!r} not found"))
    cohorts = ds.spec.get("cohorts", {})
    default = ds.spec.get("default_cohort")
    if default and default not in cohorts:
        out.append(Diagnostic("error", "cohort_unknown", f"default_cohort {default!r} not "
                                                         "declared"))
    for mode, comp in ds.spec.get("components", {}).items():
        if mode not in COMPONENT_MODES:
            out.append(Diagnostic("error", "component_unknown", f"unknown component {mode!r}"))
            continue
        if comp.get("cohort") and comp["cohort"] not in cohorts:
            out.append(Diagnostic("error", "cohort_unknown",
                                  f"components.{mode}.cohort {comp['cohort']!r} not declared"))
        for key in ("text_input", "text_reference"):
            if comp.get(key) and comp[key] not in ds.spec.get("text_inputs", {}):
                out.append(Diagnostic("error", "text_input_unknown",
                                      f"components.{mode}.{key} {comp[key]!r} not declared"))
    return out


def _check_document(ds: Dataset, doc_id: str) -> list[Diagnostic]:
    doc = ds.documents[doc_id]
    out = []

    def add(level: str, code: str, message: str) -> None:
        out.append(Diagnostic(level, code, message, doc_id))

    if not (ds.root / doc.source_path).is_file():
        add("error", "missing_file", f"source document not found: {doc.source_path}")
    if doc.prepared_path and not (ds.root / doc.prepared_path).is_file():
        add("error", "missing_file", f"prepared copy not found: {doc.prepared_path}")
    if doc.approval_row is None:
        add("warning", "not_in_approval_queue", "not in the approval queue (never evaluated)")
    approved, reason = ds.approval(doc_id)
    if not doc.reference_path.is_file():
        level = "error" if doc.approval_row is not None and reason.startswith("approved") \
            else "warning"
        add(level, "reference_missing", f"no reference file {doc.reference_path.name} "
                                        f"({reason})")
        return out
    if doc.reference is None:
        add("error", "reference_invalid", f"{doc.reference_path.name}: {doc.reference_error}")
        return out
    if not approved:
        add("warning", "reference_not_approved", reason)
    ref = doc.reference
    if not isinstance(ref, dict):
        add("error", "reference_invalid", "reference must be a JSON object")
        return out
    if ref.get("document_id") != doc_id:
        add("error", "reference_inconsistent",
            f"reference document_id {ref.get('document_id')!r} != {doc_id!r}")
    if ref.get("filename") != doc.filename:
        add("error", "reference_inconsistent",
            f"reference filename {ref.get('filename')!r} != manifest {doc.filename!r}")
    ref_type = (ref.get("classification") or {}).get("type")
    if not isinstance(ref_type, str) or ref_type not in ds.labels:
        add("error", "reference_type_invalid", f"classification.type {ref_type!r} is not in "
                                               "the label set")
    type_col = ds.spec["approval"].get("type_column")
    if type_col and doc.approval_row and doc.approval_row.get(type_col) != ref_type:
        add("error", "reference_inconsistent",
            f"approval queue {type_col} {doc.approval_row.get(type_col)!r} != reference type "
            f"{ref_type!r}")
    if doc.collection_type is not None and doc.collection_type != ref_type:
        add("warning", "collection_type_differs",
            f"manifest collection type {doc.collection_type!r} differs from the reference type "
            f"{ref_type!r} (the reference is authoritative)")
    out += [Diagnostic(d.level, d.code, d.message, doc_id) for d in _check_fields(ds, ref)]
    return out


def _value_error(spec: dict, value: object) -> str | None:
    kind = spec["type"]
    if kind == "boolean":
        return None if isinstance(value, bool) else "must be true or false"
    if value is None:
        return None
    if kind == "list":
        if not isinstance(value, list):
            return "must be a list (use [] for absent)"
        if not all(isinstance(v, str) and v.strip() for v in value):
            return "list items must be non-empty strings"
        return None
    if not isinstance(value, str) or not value.strip():
        return "must be a non-empty string or null"
    if kind == "date":
        for pattern in DATE_FORMATS:
            try:
                datetime.strptime(value, pattern)  # noqa: DTZ007 - date only
                return None
            except ValueError:
                pass
        return f"must be a date ({', '.join(DATE_FORMATS)}) or null"
    return None


def _check_fields(ds: Dataset, ref: dict) -> list[Diagnostic]:
    out = []
    data = ref.get("extracted_data")
    if not isinstance(data, dict):
        return [Diagnostic("error", "extracted_data_invalid", "extracted_data must be an object")]
    rules = ref.get("scoring_exclusions") or {}
    if not isinstance(rules, dict) or set(rules) - {"not_evaluated", "extractor_only"}:
        return [Diagnostic("error", "exclusion_invalid", "scoring_exclusions may only contain "
                                                         "not_evaluated and extractor_only")]
    not_eval = rules.get("not_evaluated") or {}
    only = rules.get("extractor_only") or {}
    for name in sorted(set(data) - set(ds.fields)):
        out.append(Diagnostic("error", "field_unknown", f"extracted_data.{name} is not a "
                                                        "defined field"))
    for name, spec in ds.fields.items():
        if name in not_eval:
            out.append(Diagnostic("permitted", "field_unannotated",
                                  f"{name}: not evaluated ({not_eval[name]})"))
            continue
        if name not in data:
            out.append(Diagnostic("error", "field_missing",
                                  f"{name}: missing; use null/[] for an absent value or "
                                  "declare it in scoring_exclusions.not_evaluated"))
            continue
        problem = _value_error(spec, data[name])
        if problem:
            out.append(Diagnostic("error", "field_value_type", f"{name}: {problem}"))
    for name, reason in not_eval.items():
        if name not in ds.fields:
            out.append(Diagnostic("error", "exclusion_invalid",
                                  f"not_evaluated.{name}: unknown field"))
        elif not isinstance(reason, str) or not reason.strip():
            out.append(Diagnostic("error", "exclusion_invalid",
                                  f"not_evaluated.{name}: a reason is required"))
        elif ds.fields[name]["type"] != "boolean" and data.get(name) not in (None, [], ""):
            # A boolean cannot be null, so its value is only a placeholder here.
            out.append(Diagnostic("warning", "exclusion_value_present",
                                  f"not_evaluated.{name}: the reference still has a value"))
    for name, rule in only.items():
        prefix = f"extractor_only.{name}"
        if name not in ds.fields:
            out.append(Diagnostic("error", "exclusion_invalid", f"{prefix}: unknown field"))
            continue
        if not isinstance(rule, dict) or not str(rule.get("reason", "")).strip():
            out.append(Diagnostic("error", "exclusion_invalid", f"{prefix}: a reason is "
                                                                "required"))
            continue
        if "items" not in rule:
            continue
        items, value = rule["items"], data.get(name)
        if ds.fields[name]["type"] != "list" or not isinstance(value, list):
            out.append(Diagnostic("error", "exclusion_invalid",
                                  f"{prefix}: items require a list field with a list value"))
        elif (not isinstance(items, list) or not items
              or not all(type(i) is int for i in items) or len(set(items)) != len(items)
              or not all(0 <= i < len(value) for i in items)):
            out.append(Diagnostic("error", "exclusion_invalid",
                                  f"{prefix}: items must be unique indexes 0..{len(value) - 1}"))
    return out


def _check_declarations(ds: Dataset) -> list[Diagnostic]:
    out = []
    for doc_id, entry in ds.spec.get("classification_references", {}).items():
        if doc_id not in ds.documents:
            out.append(Diagnostic("error", "declaration_unknown_document",
                                  "classification_references entry for an unknown document",
                                  doc_id))
            continue
        status = entry.get("status")
        if status not in CLASSIFICATION_STATUS:
            out.append(Diagnostic("error", "classification_status",
                                  f"status must be one of {sorted(CLASSIFICATION_STATUS)}", doc_id))
        elif status == "unresolved":
            if not str(entry.get("reason", "")).strip():
                out.append(Diagnostic("error", "classification_status",
                                      "an unresolved classification reference needs a reason",
                                      doc_id))
            else:
                out.append(Diagnostic("permitted", "classification_unresolved",
                                      entry["reason"], doc_id))
        for key in ("decision", "previous_version"):
            if entry.get(key) and not (ds.root / entry[key]).is_file():
                out.append(Diagnostic("error", "missing_file",
                                      f"classification_references.{key} not found: {entry[key]}",
                                      doc_id))
    for name, cohort in ds.spec.get("cohorts", {}).items():
        for doc_id, reason in cohort.get("exclude", {}).items():
            if doc_id not in ds.documents:
                out.append(Diagnostic("error", "declaration_unknown_document",
                                      f"cohort {name!r} excludes an unknown document", doc_id))
            elif not isinstance(reason, str) or not reason.strip():
                out.append(Diagnostic("error", "cohort_reason",
                                      f"cohort {name!r}: an exclusion reason is required", doc_id))
    return out


def _check_mode(ds: Dataset, mode: str, cohort: str | None) -> list[Diagnostic]:
    out = []
    comp = ds.component(mode)
    name = ds.cohort_name(cohort, mode)
    if name is not None and name not in ds.spec.get("cohorts", {}):
        return [Diagnostic("error", "cohort_unknown", f"cohort {name!r} not declared")]
    if mode in ("classifier", "end_to_end") and not ds.labels:
        out.append(Diagnostic("error", "mode_incompatible", f"{mode}: no label set declared"))
    if mode in ("extractor", "end_to_end") and not ds.fields:
        out.append(Diagnostic("error", "mode_incompatible", f"{mode}: no fields declared"))
    if mode in ("classifier", "extractor") and not comp.get("text_input"):
        out.append(Diagnostic("error", "mode_incompatible",
                              f"{mode}: components.{mode}.text_input is not declared"))
    if mode == "ocr" and not comp.get("text_reference"):
        out.append(Diagnostic("warning", "mode_incomplete",
                              "ocr: no components.ocr.text_reference; text agreement metrics "
                              "(CER/WER) are unavailable"))
    if mode == "ocr" and comp.get("text_reference"):
        ref = ds.text_input(comp["text_reference"])
        if not ref.get("independent_ground_truth", False):
            out.append(Diagnostic("info", "ocr_reference_not_ground_truth",
                                  f"ocr: text reference {comp['text_reference']!r} is not "
                                  "independent ground truth; report agreement, not accuracy"))
    if any(d.level == "error" for d in out):
        return out
    eligible, skipped = ds.eligibility(mode, cohort)
    excluded = ds.cohort_exclusions(cohort, mode)
    for item in skipped:
        level = "info" if item["document_id"] in excluded else "warning"
        out.append(Diagnostic(level, "not_eligible", f"{mode}: {item['reason']}",
                              item["document_id"]))
    if not eligible:
        out.append(Diagnostic("error", "mode_incompatible", f"{mode}: no eligible documents"))
    else:
        out.append(Diagnostic("info", "eligible", f"{mode}: {len(eligible)} of "
                                                  f"{len(ds.documents)} documents eligible "
                                                  f"(cohort {name!r})"))
    return out


def _check_lock(ds: Dataset) -> list[Diagnostic]:
    path = ds.root / LOCK
    if not path.is_file():
        return [Diagnostic("warning", "lock_missing",
                           f"no {LOCK}; file integrity cannot be verified")]
    lock = json.loads(path.read_text(encoding="utf-8"))
    now = ds.fingerprints()
    out = []
    old, new = lock.get("files", {}), now["files"]
    for rel in sorted(set(old) | set(new)):
        if rel not in new:
            out.append(Diagnostic("error", "integrity_missing", f"{rel} is in the lock but "
                                                                "missing"))
        elif rel not in old:
            out.append(Diagnostic("error", "integrity_added", f"{rel} was added after the lock"))
        elif old[rel] != new[rel]:
            out.append(Diagnostic("error", "integrity_changed", f"{rel} changed after the lock"))
    if out:
        out.append(Diagnostic("info", "integrity_hint",
                              "if the change is intended, raise version/reference_version and "
                              "run `dataset_spec.py lock`"))
    for key in ("version", "reference_version"):
        if lock.get(key) != now[key]:
            out.append(Diagnostic("warning", "lock_version",
                                  f"lock {key} {lock.get(key)!r} != description {now[key]!r}"))
    return out


def _apply_acknowledgements(ds: Dataset, diagnostics: list[Diagnostic]) -> list[Diagnostic]:
    acks = ds.spec.get("acknowledged", [])
    used = set()
    out = []
    for d in diagnostics:
        match = next((i for i, a in enumerate(acks)
                      if d.level == "warning" and a.get("code") == d.code
                      and a.get("document_id") == d.document_id), None)
        if match is None:
            out.append(d)
            continue
        used.add(match)
        out.append(Diagnostic("permitted", d.code,
                              f"{d.message} -- acknowledged: {acks[match].get('reason', '')}",
                              d.document_id))
    for i, a in enumerate(acks):
        if not str(a.get("reason", "")).strip():
            out.append(Diagnostic("error", "acknowledgement_invalid",
                                  "an acknowledgement needs a reason", a.get("document_id")))
        elif i not in used:
            out.append(Diagnostic("warning", "acknowledgement_unused",
                                  f"acknowledgement for {a.get('code')!r} matches no warning",
                                  a.get("document_id")))
    return out


def cohort_exclusions_for(root: Path | str, mode: str,
                          cohort: str | None = None) -> tuple[dict[str, str], str | None]:
    """Runner helper: ({document_id: reason}, cohort name) from the description.

    A dataset without ``dataset.json`` has no cohort exclusions. An invalid
    description raises DatasetError (never silently ignored).
    """
    if not (Path(root) / DESCRIPTION).is_file():
        return {}, None
    ds = load(root)
    return ds.cohort_exclusions(cohort, mode), ds.cohort_name(cohort, mode)


def write_lock(ds: Dataset) -> dict:
    lock = {"generated_at": datetime.now(UTC).isoformat(), **ds.fingerprints()}
    (ds.root / LOCK).write_text(json.dumps(lock, ensure_ascii=False, indent=2) + "\n",
                                encoding="utf-8")
    return lock


def summary(ds: Dataset) -> dict:
    refs = [d.reference for d in ds.documents.values() if isinstance(d.reference, dict)]
    absent = unannotated = annotated = 0
    for ref in refs:
        not_eval = (ref.get("scoring_exclusions") or {}).get("not_evaluated") or {}
        for name in ds.fields:
            value = (ref.get("extracted_data") or {}).get(name)
            if name in not_eval:
                unannotated += 1
            elif value is None or value == []:
                absent += 1
            else:
                annotated += 1
    fp = ds.fingerprints()
    return {
        "dataset_id": ds.dataset_id, "version": ds.spec["version"],
        "reference_version": ds.spec["reference_version"], "documents": len(ds.documents),
        "labels_supported": len(ds.supported_labels), "fields": list(ds.fields),
        "field_values": {"present": annotated, "absent": absent, "unannotated": unannotated},
        "eligibility": {m: len(ds.eligibility(m)[0]) for m in COMPONENT_MODES},
        "dataset_fingerprint": fp["dataset_fingerprint"],
        "reference_fingerprint": fp["reference_fingerprint"],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    v = sub.add_parser("validate", help="validate a dataset (exit 1 on errors)")
    v.add_argument("dataset", type=Path)
    v.add_argument("--mode", choices=MODES, default="structure")
    v.add_argument("--cohort")
    v.add_argument("--quiet", action="store_true", help="hide info and permitted entries")
    d = sub.add_parser("describe", help="print a summary with fingerprints")
    d.add_argument("dataset", type=Path)
    lk = sub.add_parser("lock", help=f"write {LOCK} (file fingerprints)")
    lk.add_argument("dataset", type=Path)
    args = parser.parse_args(argv)
    try:
        ds = load(args.dataset)
    except DatasetError as exc:
        print(f"ERROR     description_invalid {exc}")
        return 1
    if args.command == "describe":
        print(json.dumps(summary(ds), ensure_ascii=False, indent=2))
        return 0
    if args.command == "lock":
        errors = [d for d in validate(ds, check_lock=False) if d.level == "error"]
        if errors:
            print("\n".join(map(str, errors)))
            print("lock not written: fix the errors first")
            return 1
        lock = write_lock(ds)
        print(f"{LOCK}: {len(lock['files'])} files, dataset {lock['dataset_fingerprint'][:12]}, "
              f"references {lock['reference_fingerprint'][:12]}")
        return 0
    diagnostics = validate(ds, args.mode, args.cohort)
    for d in diagnostics:
        if not args.quiet or d.level in ("error", "warning"):
            print(d)
    counts = {level: sum(d.level == level for d in diagnostics) for level in LEVELS}
    print(f"{ds.dataset_id} ({args.mode}): " + ", ".join(f"{counts[k]} {k}" for k in LEVELS))
    return 1 if counts["error"] else 0


if __name__ == "__main__":
    sys.exit(main())
