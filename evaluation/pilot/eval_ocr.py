"""OCR evaluation: records from a saved OCR batch and metrics (#518, stage S3).

No OCR or model requests. Reads ``runs/ocr_batches/<batch>/`` (written by
``run_ocr_batch.py``) and the reference text declared for the ``ocr``
component in ``dataset.json``. Normalisation, page metrics, checkbox and
critical-item analysis reuse ``ocr_quality_analysis``; this module adds the
edit-operation breakdown (insertions, deletions, substitutions).

Record units: ``{"page": n}`` (recognition quality), ``{"checkbox": i}``,
``{"critical": i}`` and ``{"document": "limits"}`` (upload, page and model
limits - kept apart from recognition errors).

The reference kind is recorded: ``independent_transcription`` only when the
text input is declared ``independent_ground_truth``; otherwise
``approximate_prepared_reference`` (CER/WER then measure agreement with a
prepared text, not error against ground truth).
"""

from __future__ import annotations

import hashlib
import re
import statistics
from collections import Counter
from pathlib import Path

import numpy as np

import dataset_spec
import eval_results as er
import eval_stats as st
import ocr_quality_analysis as oqa

MATCH, SUB, DEL, INS, FREE = range(5)
CRITICAL_OUTCOME = {"exact": "exact", "exact_at_anchor": "exact", "corrupted": "corrupted",
                    "missing": "missing", "missing_or_garbled": "missing",
                    "context_not_recognised": "context_not_recognised"}
OUT_OF_SCOPE = "not_in_reference_text_p1_10"


# --------------------------------------------------------------------------
# Configurable rules (defaults: the German administrative rules of S3)
# --------------------------------------------------------------------------

def default_rules() -> dict:
    """The default OCR evaluation rules as plain JSON (German administrative)."""
    return {"reliability_rule": dict(oqa.RELIABILITY),
            "model_char_limit": oqa.MODEL_CHAR_LIMIT,
            "critical_patterns": {k: {"pattern": p.pattern,
                                      "ignore_case": bool(p.flags & re.IGNORECASE)}
                                  for k, p in oqa.CRITICAL_PATTERNS.items()}}


def normalise_rules(rules: dict | None) -> dict:
    """Validate rules; missing keys take the defaults. Raises ValueError."""
    out = default_rules()
    rules = dict(rules or {})
    unknown = sorted(set(rules) - set(out))
    if unknown:
        raise ValueError(f"unknown OCR rule keys: {', '.join(unknown)}")
    if "reliability_rule" in rules:
        rr = rules["reliability_rule"]
        if set(rr) != {"min_ref_chars", "max_gaps_per_100_words"} or \
                not all(isinstance(v, (int, float)) and v >= 0 for v in rr.values()):
            raise ValueError("reliability_rule needs non-negative min_ref_chars and "
                             "max_gaps_per_100_words")
        out["reliability_rule"] = dict(rr)
    if "model_char_limit" in rules:
        if not isinstance(rules["model_char_limit"], int) or rules["model_char_limit"] < 1:
            raise ValueError("model_char_limit must be a positive integer")
        out["model_char_limit"] = rules["model_char_limit"]
    if "critical_patterns" in rules:
        pats = rules["critical_patterns"]
        if not isinstance(pats, dict) or not pats:
            raise ValueError("critical_patterns must be a non-empty object")
        for kind, spec in pats.items():
            try:
                re.compile(spec["pattern"])
            except (KeyError, TypeError, re.error) as exc:
                raise ValueError(f"critical pattern {kind!r} invalid: {exc}") from exc
        out["critical_patterns"] = {k: {"pattern": v["pattern"],
                                        "ignore_case": bool(v.get("ignore_case"))}
                                    for k, v in pats.items()}
    return out


def compiled_patterns(rules: dict) -> dict:
    return {k: re.compile(v["pattern"], re.IGNORECASE if v["ignore_case"] else 0)
            for k, v in rules["critical_patterns"].items()}


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------
# Edit operations
# --------------------------------------------------------------------------

def edit_operations(ref, hyp, free_rows=None) -> dict:
    """Levenshtein distance with its insertion/deletion/substitution counts.

    Same cost model as ``ocr_quality_analysis.levenshtein`` (unit costs;
    inserting after reference position ``i`` is free where ``free_rows[i]``,
    i.e. at a gap/marker in the reference). Ties are broken in the order
    match/substitution, deletion, insertion; the *distance* is unique, the
    split between operation types is that of this canonical alignment.
    ``free_insertions`` (hypothesis symbols aligned to a reference gap) are
    reported separately and are not errors.
    """
    a, b = oqa._codes(ref), oqa._codes(hyp)
    n, m = len(a), len(b)
    idx = np.arange(m + 1, dtype=np.int64)
    free = np.zeros(n + 1, dtype=bool) if free_rows is None else np.asarray(free_rows)
    move = np.empty((n + 1, m + 1), dtype=np.uint8)
    if free[0]:
        prev = np.zeros(m + 1, dtype=np.int64)
        move[0, 1:] = FREE
    else:
        prev = idx.copy()
        move[0, 1:] = INS
    move[0, 0] = MATCH
    for i in range(1, n + 1):
        neq = b != a[i - 1]
        diag = prev[:-1] + neq
        up = prev[1:] + 1
        cur = np.empty(m + 1, dtype=np.int64)
        cur[0] = prev[0] + 1
        cur[1:] = np.minimum(up, diag)
        cur = np.minimum.accumulate(cur) if free[i] else np.minimum.accumulate(cur - idx) + idx
        row = np.full(m + 1, FREE if free[i] else INS, dtype=np.uint8)
        is_up = cur[1:] == up
        row[1:][is_up] = DEL
        is_diag = cur[1:] == diag
        row[1:][is_diag] = np.where(neq[is_diag], SUB, MATCH)
        row[0] = DEL
        move[i] = row
        prev = cur
    counts = Counter()
    i, j = n, m
    while i or j:
        op = move[i, j]
        counts[int(op)] += 1
        if op in (MATCH, SUB):
            i, j = i - 1, j - 1
        elif op == DEL:
            i -= 1
        else:
            j -= 1
    result = {"distance": int(prev[m]), "insertions": counts[INS], "deletions": counts[DEL],
              "substitutions": counts[SUB], "matches": counts[MATCH],
              "free_insertions": counts[FREE]}
    if result["insertions"] + result["deletions"] + result["substitutions"] != result["distance"]:
        raise AssertionError("edit operation counts do not add up to the distance")
    return result


def char_operations(ref_text: str, hyp: str) -> dict:
    """Character operations, normalised as ``ocr_quality_analysis.error_rate``."""
    ref_s, _ = oqa.reference_string(ref_text)
    ref_chars, free = oqa.strip_gaps(ref_s)
    return edit_operations(ref_chars, hyp, free)


def word_operations(ref_text: str, hyp: str) -> dict:
    """Word operations (whitespace tokens; marker words are gaps)."""
    words, free = oqa.word_tokens(ref_text)
    vocab: dict[str, int] = {}
    ids = [vocab.setdefault(w, len(vocab)) for w in words]
    hyp_ids = [vocab.setdefault(w, len(vocab)) for w in hyp.split()]
    return edit_operations(ids, hyp_ids, free)


# --------------------------------------------------------------------------
# Records
# --------------------------------------------------------------------------

def reference_pages(path: Path) -> dict[int, str]:
    if not path.is_file():
        return {}
    parts = oqa.PAGE_SPLIT.split(path.read_text(encoding="utf-8"))
    return {int(parts[i]): parts[i + 1] for i in range(1, len(parts) - 1, 2)}


def build_records(dataset: dataset_spec.Dataset, batch_id: str, cohort: str | None = None,
                  critical_fields: tuple[str, ...] | None = None,
                  rules: dict | None = None) -> tuple[list[dict], dict]:
    """Records for every planned page, checkbox, critical item and document.

    ``rules`` (see ``normalise_rules``) sets the page reliability rule, the
    model character limit and the critical-information patterns; the
    defaults are the German administrative rules. Every page record carries
    the fingerprint of its reference page text (``input_ref.reference_sha256``)
    and the reference quality status (``details.reference_quality``).
    """
    rules = normalise_rules(rules)
    patterns = compiled_patterns(rules)
    limit = rules["model_char_limit"]
    name = dataset.component("ocr").get("text_reference")
    text_input = dataset.text_input(name)
    ref_kind = ("independent_transcription" if text_input.get("independent_ground_truth")
                else "approximate_prepared_reference")
    fields = tuple(critical_fields if critical_fields is not None else dataset.fields)
    batch, plan, pages = oqa.load_batch(dataset.root, batch_id)
    eligible, skipped = dataset.eligibility("ocr", cohort)
    reasons = {s["document_id"]: s["reason"] for s in skipped}
    records = []
    for doc in plan["documents"]:
        doc_id = doc["document_id"]
        doc_ok = doc_id in eligible
        recs = pages.get(doc_id, {})
        ref = reference_pages(dataset.text_path(name, doc_id)) if doc_ok else {}
        ocr_by_page = {n: r["page_text"] for n, r in recs.items()}
        complete = bool(doc["pages"]) and set(recs) == set(doc["pages"])
        base = {"variant": doc.get("variant"), "reference_kind": ref_kind}
        if doc.get("modified_input"):
            base["modified_input"] = True
        for n in doc["pages"]:
            r = recs.get(n)
            execution = "success" if r else "technical_failure"
            elig = "eligible" if doc_ok and n in ref else (
                "no_reference" if doc_ok else "not_in_cohort")
            details = {**base, "duration_s": r["duration_s"] if r else None,
                       "empty_page": (not r["page_text"].strip()) if r else None,
                       "fallback_html": r["fallback_html"] if r else None}
            scored = elig == "eligible" and execution == "success"
            if scored:
                hyp = oqa.collapse(r["page_text"])
                details.update(oqa.page_metrics(ref[n], r["page_text"],
                                                rules["reliability_rule"]))
                details["char_ops"] = char_operations(ref[n], hyp)
                details["word_ops"] = word_operations(ref[n], hyp)
                if details["char_ops"]["distance"] != details["char_edits"] or \
                        details["word_ops"]["distance"] != details["word_edits"]:
                    raise AssertionError(f"{doc_id} p{n}: operation counts disagree")
            details["reference_quality"] = {
                "kind": ref_kind,
                "independent_ground_truth": bool(text_input.get("independent_ground_truth")),
                "reliable": details.get("reliable") if scored else None}
            records.append(er.record(
                "ocr", doc_id, None, {"page": n}, execution_status=execution,
                eligibility=elig, exclusion_reason=None if doc_ok else reasons.get(doc_id),
                automatic_outcome="scored" if scored else None,
                outcome="scored" if scored else None,
                outcome_basis="automatic" if scored else "not_scored",
                error=None if r else "page not converted",
                input_ref={"document": doc.get("input_path") or doc.get("original_filename"),
                           "reference": f"{text_input['folder']}/{doc_id}.txt",
                           "reference_sha256": _sha(ref[n]) if n in ref else None,
                           "input_sha256": doc.get("input_sha256")},
                result_ref={"batch": batch_id, "page_record": f"pages/{doc_id}/p{n:02d}_a*.json"},
                details=details))
        if doc_ok and complete:
            for i, box in enumerate(oqa.checkbox_analysis(oqa.checkbox_items(ref),
                                                          ocr_by_page), 1):
                out = "recoverable" if box["state_recoverable"] else "not_recoverable"
                records.append(er.record(
                    "ocr", doc_id, None, {"checkbox": i}, execution_status="success",
                    eligibility="eligible", automatic_outcome=out, outcome=out,
                    outcome_basis="automatic", details={**base, **box}))
            text_path = batch / "document_text" / f"{doc_id}.txt"
            doc_text = text_path.read_text(encoding="utf-8") if text_path.is_file() else ""
            ref_full = "\n".join(ref[n] for n in sorted(ref))
            reference = dataset.documents[doc_id].reference or {}
            items = oqa.critical_items(ref, reference, fields, patterns)
            for i, item in enumerate(oqa.critical_analysis(items, doc_text, ref_full, ref,
                                                           ocr_by_page, limit), 1):
                in_scope = item["status"] != OUT_OF_SCOPE
                out = CRITICAL_OUTCOME[item["status"]] if in_scope else None
                records.append(er.record(
                    "ocr", doc_id, None, {"critical": i}, execution_status="success",
                    eligibility="eligible" if in_scope else "excluded",
                    exclusion_reason=None if in_scope else
                    "value only in an approved field, not in the transcribed reference pages",
                    automatic_outcome=out, outcome=out,
                    outcome_basis="automatic" if in_scope else "not_scored",
                    expected=item["value"], details={**base, **item}))
        text_path = batch / "document_text" / f"{doc_id}.txt"
        doc_text = text_path.read_text(encoding="utf-8") if text_path.is_file() else None
        model_chars = len(oqa.collapse(doc_text)) if doc_text is not None else None
        ref_chars = (len(oqa.collapse(oqa.MARKER.sub(" ", "\n".join(ref.values()))))
                     if ref else None)
        gate = doc.get("upload_gate") or {}
        # A production upload rejection is a production outcome (like the
        # end-to-end "not processed by production"), not a technical failure.
        # (A rejected original processed through its prepared copy is complete.)
        rejected = gate.get("accepted") is False and not complete
        records.append(er.record(
            "ocr", doc_id, None, {"document": "limits"},
            execution_status=("success" if complete else "not_run" if rejected
                              else "technical_failure"),
            error=("not processed by production: upload rejected ("
                   + "; ".join(gate.get("reasons", [])) + ")") if rejected else None,
            eligibility="eligible" if doc_ok else "not_in_cohort",
            exclusion_reason=None if doc_ok else reasons.get(doc_id),
            outcome_basis="not_scored", details={
                **base, "upload_accepted": gate.get("accepted"),
                "upload_rejection": "; ".join(gate.get("reasons", [])),
                "input_total_pages": doc.get("input_total_pages"),
                "original_total_pages": doc.get("original_total_pages"),
                "pages_planned": len(doc["pages"]), "pages_converted": len(recs),
                "pages_beyond_limit": doc.get("pages_beyond_limit"),
                "model_chars_before_limit": model_chars,
                "truncated_at_model_limit": (model_chars > limit
                                             if model_chars is not None else None),
                "reference_truncated": (ref_chars > limit
                                        if ref_chars is not None else None),
                "duration_s": round(sum(r["duration_s"] for r in recs.values()), 2)
                if recs else None}))
    sources = {"ocr_batch": batch_id, "plan_fingerprint": plan.get("fingerprint"),
               "reference": name, "reference_kind": ref_kind}
    return records, sources


def configuration(sources: dict, cohort: str | None,
                  critical_fields: tuple[str, ...] | None, rules: dict | None = None) -> dict:
    """Evaluation configuration. Critical patterns are recorded only when they
    differ from the defaults (so default configurations keep their run IDs)."""
    rules = normalise_rules(rules)
    cfg = {"evaluator": "eval_ocr", "format_version": er.FORMAT_VERSION, "cohort": cohort,
           "reliability_rule": rules["reliability_rule"],
           "model_char_limit": rules["model_char_limit"],
           "critical_fields": list(critical_fields) if critical_fields is not None else None,
           "ocr_configuration": sources.get("plan_fingerprint")}
    if rules["critical_patterns"] != default_rules()["critical_patterns"]:
        cfg["critical_patterns"] = rules["critical_patterns"]
    return cfg


# --------------------------------------------------------------------------
# Metrics
# --------------------------------------------------------------------------

def _sum(rows: list[dict], key: str, sub: str | None = None) -> int:
    return sum((r["details"][key][sub] if sub else r["details"][key]) for r in rows)


def error_view(pages: list[dict]) -> dict:
    """CER/WER with explicit aggregation.

    micro: sum(edits) / sum(reference units) over pages; macro: mean of the
    exact page rates; document_macro: mean over documents of the per-document
    micro rate; median: median exact page rate. Pages without reference units
    are left out. Edits = insertions + deletions + substitutions.
    """
    if not pages:
        return {"pages": 0}
    docs = st.by_document(pages)
    out = {"pages": len(pages), "documents": len(docs)}
    for unit, edits, total, rate, ops in (("char", "char_edits", "ref_chars", "cer", "char_ops"),
                                          ("word", "word_edits", "ref_words", "wer", "word_ops")):
        # Exact page rates (the stored page values are rounded to 4 digits).
        rates = [r["details"][edits] / r["details"][total] for r in pages
                 if r["details"][total]]
        doc_rates = [st.ratio(_sum(v, edits), _sum(v, total), 6) for v in docs.values()
                     if _sum(v, total)]
        out[f"{rate}_micro"] = st.ratio(_sum(pages, edits), _sum(pages, total))
        out[f"{rate}_macro"] = round(statistics.mean(rates), 4) if rates else None
        out[f"{rate}_median"] = round(statistics.median(rates), 4) if rates else None
        out[f"{rate}_document_macro"] = (round(statistics.mean(doc_rates), 4)
                                         if doc_rates else None)
        out[f"{unit}_reference_units"] = _sum(pages, total)
        for op in ("insertions", "deletions", "substitutions", "free_insertions"):
            out[f"{unit}_{op}"] = _sum(pages, ops, op)
    out["cer_ci_micro"] = st.ratio(_sum(pages, "char_edits_ci"), _sum(pages, "ref_chars"))
    out["wer_ci_micro"] = st.ratio(_sum(pages, "word_edits_ci"), _sum(pages, "ref_words"))
    common, ref_t, ocr_t = (_sum(pages, k) for k in ("common_tokens", "ref_tokens",
                                                      "ocr_tokens"))
    out.update({
        "token_recall_micro": st.ratio(common, ref_t),
        "token_precision_micro": st.ratio(common, ocr_t),
        "missing_tokens": _sum(pages, "missing_tokens"),
        "extra_tokens": _sum(pages, "extra_tokens"),
        "duplicated_5gram_excess": _sum(pages, "duplicated_5gram_excess"),
        "reading_order": {"ref_lines": _sum(pages, "ref_lines"),
                          "matched_lines": _sum(pages, "matched_lines"),
                          "lines_out_of_order": _sum(pages, "lines_out_of_order"),
                          "out_of_order_rate": st.ratio(_sum(pages, "lines_out_of_order"),
                                                        _sum(pages, "matched_lines"))},
        "garbled_lines": _sum(pages, "garbled_lines"),
        "cer_uncertainty": st.cluster_bootstrap(
            pages, lambda rs: _sum(rs, "char_edits"), lambda rs: _sum(rs, "ref_chars")),
    })
    return out


def metrics(records: list[dict]) -> dict:
    pages = [r for r in records if "page" in r["unit"] and r["eligibility"] != "not_in_cohort"]
    scored = [r for r in pages if r["outcome"] == "scored"]
    reliable = [r for r in scored if r["details"]["reliable"]]
    converted = [r for r in pages if r["execution_status"] == "success"]
    durations = [r["details"]["duration_s"] for r in converted
                 if r["details"]["duration_s"] is not None]
    boxes = [r for r in records if "checkbox" in r["unit"]]
    crit = [r for r in records if "critical" in r["unit"]]
    limits = [r for r in records if "document" in r["unit"] and r["eligibility"] == "eligible"]
    kinds = sorted({r["details"]["kind"] for r in crit})
    return {
        "reference_kind": sorted({r["details"]["reference_kind"] for r in pages}),
        "pages": {"planned": len(pages), "converted": len(converted),
                  "failed": len(pages) - len(converted),
                  "technical_failure_rate": st.ratio(len(pages) - len(converted), len(pages)),
                  "empty": sum(bool(r["details"]["empty_page"]) for r in converted),
                  "fallback_html": sum(bool(r["details"]["fallback_html"]) for r in converted),
                  "without_reference": sum(r["eligibility"] == "no_reference" for r in pages),
                  "scored": len(scored), "reliable": len(reliable),
                  "unreliable": [f"{r['document_id']} p{r['unit']['page']}" for r in scored
                                 if not r["details"]["reliable"]]},
        "completeness": {"documents": len(limits),
                         "complete": sum(r["execution_status"] == "success" for r in limits)},
        "all_scored_pages": error_view(scored),
        "reliable_pages": error_view(reliable),
        "checkboxes": {"total": len(boxes),
                       "recoverable": sum(r["outcome"] == "recoverable" for r in boxes),
                       "recoverable_rate": st.ratio(sum(r["outcome"] == "recoverable"
                                                        for r in boxes), len(boxes)),
                       "by_state_signal": dict(Counter(r["details"]["state_signal"]
                                                       for r in boxes))},
        "critical": {k: {"in_scope": sum(r["details"]["kind"] == k and r["outcome"] is not None
                                         for r in crit),
                         "exact": sum(r["details"]["kind"] == k and r["outcome"] == "exact"
                                      for r in crit),
                         "exact_rate": st.ratio(
                             sum(r["details"]["kind"] == k and r["outcome"] == "exact"
                                 for r in crit),
                             sum(r["details"]["kind"] == k and r["outcome"] is not None
                                 for r in crit)),
                         "by_status": dict(Counter(r["details"]["status"] for r in crit
                                                   if r["details"]["kind"] == k))}
                     for k in kinds},
        "limits": {
            "upload_rejected": sorted(r["document_id"] for r in limits
                                      if r["details"]["upload_accepted"] is False),
            "documents_with_pages_beyond_limit": sum(bool(r["details"]["pages_beyond_limit"])
                                                     for r in limits),
            "pages_beyond_limit": sum(r["details"]["pages_beyond_limit"] or 0 for r in limits),
            "ocr_text_truncated_at_model_limit": sum(bool(r["details"]
                                                          ["truncated_at_model_limit"])
                                                     for r in limits),
            "reference_truncated_at_model_limit": sum(bool(r["details"]["reference_truncated"])
                                                      for r in limits),
        },
        "duration": {"total_s": round(sum(durations), 1) if durations else None,
                     "per_page_median_s": (round(statistics.median(durations), 2)
                                           if durations else None),
                     "per_page_max_s": max(durations) if durations else None},
    }
