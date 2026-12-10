"""Shared statistics for evaluation records (#518, stages S3 and S5).

Repetitions of one document are not independent observations. Uncertainty is
therefore estimated with a *document-clustered* percentile bootstrap: whole
documents (with all their repetitions and fields) are resampled with
replacement. The seed is fixed, so results are reproducible.

``paired_cluster_bootstrap`` (S5) does the same for the *difference* between
two result sets on the same documents: each resample draws documents, and
both the baseline and the candidate ratio are computed on the drawn
documents, so the pairing of units is kept.
"""

from __future__ import annotations

import random
from collections import defaultdict
from collections.abc import Callable

BOOTSTRAP_RESAMPLES = 2000
BOOTSTRAP_SEED = 518
SMALL_SAMPLE_DOCUMENTS = 10


def ratio(num: float, den: float, digits: int = 4) -> float | None:
    """``num / den`` rounded; ``None`` when the denominator is 0 (undefined)."""
    return round(num / den, digits) if den else None


def prf(tp: int, fp: int, fn: int) -> dict:
    """Precision TP/(TP+FP), recall TP/(TP+FN), F1 2TP/(2TP+FP+FN)."""
    return {"tp": tp, "fp": fp, "fn": fn, "precision": ratio(tp, tp + fp),
            "recall": ratio(tp, tp + fn), "f1": ratio(2 * tp, 2 * tp + fp + fn)}


def by_document(records: list[dict]) -> dict[str, list[dict]]:
    groups: dict[str, list[dict]] = defaultdict(list)
    for rec in records:
        groups[rec["document_id"]].append(rec)
    return dict(sorted(groups.items()))


def by_repetition(records: list[dict]) -> dict[int, list[dict]]:
    groups: dict[int, list[dict]] = defaultdict(list)
    for rec in records:
        groups[rec["repetition"]].append(rec)
    return dict(sorted(groups.items(), key=lambda kv: (kv[0] is None, kv[0] or 0)))


def cluster_bootstrap(records: list[dict], numerator: Callable[[list[dict]], float],
                      denominator: Callable[[list[dict]], float],
                      resamples: int = BOOTSTRAP_RESAMPLES, seed: int = BOOTSTRAP_SEED,
                      level: float = 0.95) -> dict:
    """Percentile CI of sum(numerator)/sum(denominator), resampling documents.

    ``numerator``/``denominator`` map one document's records to a number. The
    point estimate is the ratio on the full data. ``None`` when fewer than two
    documents contribute to the denominator.
    """
    docs = by_document(records)
    parts = [(numerator(r), denominator(r)) for r in docs.values()]
    parts = [p for p in parts if p[1]]
    total_den = sum(d for _, d in parts)
    point = ratio(sum(n for n, _ in parts), total_den)
    if len(parts) < 2:
        return {"estimate": point, "low": None, "high": None, "documents": len(parts),
                "method": "document-clustered percentile bootstrap"}
    rng = random.Random(seed)
    values = []
    for _ in range(resamples):
        sample = [parts[rng.randrange(len(parts))] for _ in parts]
        den = sum(d for _, d in sample)
        values.append(sum(n for n, _ in sample) / den)
    values.sort()
    alpha = (1 - level) / 2
    low = values[int(alpha * (resamples - 1))]
    high = values[int((1 - alpha) * (resamples - 1) + 0.5)]
    return {"estimate": point, "low": round(low, 4), "high": round(high, 4),
            "documents": len(parts), "resamples": resamples, "seed": seed, "level": level,
            "method": "document-clustered percentile bootstrap"}


def paired_cluster_bootstrap(parts: list[tuple[str, float, float, float, float]],
                             resamples: int = BOOTSTRAP_RESAMPLES,
                             seed: int = BOOTSTRAP_SEED, level: float = 0.95,
                             digits: int = 4) -> dict:
    """Percentile CI of ``candidate ratio - baseline ratio``, resampling documents.

    ``parts``: one tuple per document ``(document_id, baseline numerator,
    baseline denominator, candidate numerator, candidate denominator)`` over
    the *paired* units of that document (all fields and repetitions). Each
    ratio is sum(numerator) / sum(denominator) over the drawn documents
    (micro aggregation, documents weighted by their units). Documents with
    both denominators 0 are left out. A resample in which either denominator
    sums to 0 is undefined; it is counted, not replaced. The interval is
    ``None`` with a ``reason`` when fewer than two documents contribute or
    the difference is undefined on the full data. ``interval_excludes_zero``
    is descriptive (no test, no multiplicity correction).
    """
    parts = sorted((p for p in parts if p[2] or p[4]), key=lambda p: p[0])
    den_b, den_c = sum(p[2] for p in parts), sum(p[4] for p in parts)
    base = ratio(sum(p[1] for p in parts), den_b, digits)
    cand = ratio(sum(p[3] for p in parts), den_c, digits)
    out = {"baseline": base, "candidate": cand,
           "difference": (round(sum(p[3] for p in parts) / den_c
                                - sum(p[1] for p in parts) / den_b, digits)
                          if den_b and den_c else None),
           "documents": len(parts), "low": None, "high": None,
           "resamples": resamples, "seed": seed, "level": level,
           "undefined_resamples": 0, "interval_excludes_zero": None,
           "small_sample": len(parts) < SMALL_SAMPLE_DOCUMENTS,
           "method": "paired document-clustered percentile bootstrap of the difference"}
    if out["difference"] is None:
        out["reason"] = "difference undefined (a denominator is 0)"
        return out
    if len(parts) < 2:
        out["reason"] = "fewer than two documents; no interval"
        return out
    rng = random.Random(seed)
    values, undefined = [], 0
    for _ in range(resamples):
        sample = [parts[rng.randrange(len(parts))] for _ in parts]
        db, dc = sum(p[2] for p in sample), sum(p[4] for p in sample)
        if not db or not dc:
            undefined += 1
            continue
        values.append(sum(p[3] for p in sample) / dc - sum(p[1] for p in sample) / db)
    out["undefined_resamples"] = undefined
    if len(values) < 2:
        out["reason"] = "too few defined resamples"
        return out
    values.sort()
    alpha = (1 - level) / 2
    low = values[int(alpha * (len(values) - 1))]
    high = values[int((1 - alpha) * (len(values) - 1) + 0.5)]
    out.update(low=round(low, digits), high=round(high, digits),
               interval_excludes_zero=low > 0 or high < 0)
    return out
