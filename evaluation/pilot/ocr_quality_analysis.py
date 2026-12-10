"""Direct OCR quality of an OCR batch against the prepared reference text (#518).

Compares the per-page production OCR text of ``run_ocr_batch.py`` with the
prepared transcription ``b1_text/<id>.txt`` (pages 1-10, ``=== PAGE n ===``).
No model is called. The prepared text is NOT independently established ground
truth (its provenance relative to OCR is undocumented); every rate below is
"agreement with the prepared text".

Normalisation (both sides): NFC, whitespace runs -> one space. In the
reference, ``[REDACTED]``, ``[UNREADABLE]``, ``[HANDWRITTEN: ...]`` and
checkbox markers ``[x]``/``[ ]`` are gaps: any OCR text at that position is
free (personal data, unreadable or handwritten content and box glyphs are not
scored as text errors). Handwriting and checkboxes are scored separately.

Per page:
- CER / WER (order-sensitive Levenshtein with free gaps), case-sensitive and
  case-folded; ``reliable`` flag (see ``RELIABILITY``).
- token recall (missing text) and precision (extra text), bag of words;
- duplicated text: OCR word 5-grams occurring more often than in the reference;
- reading order: matched reference lines, Kendall tau of their OCR positions,
  share of lines outside the longest in-order chain; ``order_excess`` =
  WER - bag-of-words error.

Per document: checkboxes, critical information (dates, times, section
references, durations, immediacy words from the reference text and from the
approved reference fields), downstream truncation at the production limit,
durations, and a comparison with the historical ``ocr_text/`` outputs.

Output: ``reports/ocr_evaluation/<batch_id>/`` (CSV files + ``metrics.json``).
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import statistics
import sys
import unicodedata
from collections import Counter
from pathlib import Path

import numpy as np

import run_extractor as rx

GAP = "\x00"
MARKER = re.compile(r"\[REDACTED\]|\[UNREADABLE\]|\[HANDWRITTEN:[^\]]*\]|\[[xX ]\]")
CHECKBOX = re.compile(r"\[([xX ])\]")
HANDWRITTEN = re.compile(r"\[HANDWRITTEN:\s*([^\]]*)\]")
PAGE_SPLIT = re.compile(r"^=== PAGE (\d+) ===[ \t]*$", re.MULTILINE)
RELIABILITY = {"min_ref_chars": 100, "max_gaps_per_100_words": 5.0}
MODEL_CHAR_LIMIT = 20000  # extraction._text_from_html / classifier default
SIM_CORRUPTED = 0.8

MONTHS = ("Januar|Februar|März|April|Mai|Juni|Juli|August|September|Oktober|November|"
          "Dezember|January|February|March|May|June|July|October|December")
NUMWORD = r"(?:\d+|eine[rmns]?|zwei|drei|vier|fünf|sechs|sieben|acht|neun|zehn|zwölf|" \
          r"dreißig|one|two|three|four|six|seven|thirty)"
CRITICAL_PATTERNS = {
    "date": re.compile(r"\b\d{1,2}\.\s?\d{1,2}\.\s?(?:\d{4}|\d{2})\b|\b\d{1,2}\.?\s(?:"
                       + MONTHS + r")\s\d{4}\b"),
    "time": re.compile(r"\b\d{1,2}[:.]\d{2}\s?Uhr\b|\b\d{1,2}:\d{2}\b"),
    "section_reference": re.compile(
        r"§§?\s?\d+[a-z]?(?:\s?(?:Abs\.|Absatz)\s?\d+[a-z]?)?(?:\s?(?:S\.|Satz)\s?\d+)?"
        r"(?:\s?Nr\.\s?\d+)?(?:\s?(?:AsylG|AufenthG|VwGO|AsylbLG|SGB\s?[IVX]+|GG|VwVfG|"
        r"AsylVfG|BGB|AufenthV|AZRG|VwZG))?"),
    "duration": re.compile(
        r"\b(?:innerhalb|binnen|within)\s(?:von\s|of\s)?" + NUMWORD +
        r"\s(?:Woche|Wochen|Tag|Tage|Tagen|Monat|Monaten|Monats|week|weeks|day|days|"
        r"month|months)\b", re.IGNORECASE),
    "immediacy": re.compile(r"\b(?:unverzüglich|sofort|umgehend|immediately|"
                            r"without delay)\b", re.IGNORECASE),
}
REFERENCE_FIELDS = ("deadline_date", "deadline_text", "appointment", "legal_procedure",
                    "required_action", "consequences")
CHECKED_GLYPHS = {"x", "X", "×", "☒", "区", "凶", "図", "⊠", "✓", "✔", "√", "K", "M", "X.", "x."}
UNCHECKED_GLYPHS = {"口", "☐", "□", "O", "o", "0", "日", "[]", "D", "■"}


# --------------------------------------------------------------------------
# Edit distance (numpy, no new dependency)
# --------------------------------------------------------------------------

def _codes(seq) -> np.ndarray:
    if isinstance(seq, str):
        return np.frombuffer(seq.encode("utf-32-le"), dtype=np.uint32).astype(np.int64)
    return np.asarray(seq, dtype=np.int64)


def levenshtein(ref, hyp, free_rows=None, semi_global: bool = False) -> tuple[int, int]:
    """Edit distance between ``ref`` and ``hyp`` (str or int sequences).

    ``free_rows[i]`` (length len(ref)+1): inserting hyp symbols after the first
    ``i`` ref symbols costs nothing (gap in the reference). ``semi_global``:
    ``ref`` may match any substring of ``hyp`` (substring search); returns
    (distance, end index in hyp). Otherwise returns (distance, len(hyp)).
    """
    a, b = _codes(ref), _codes(hyp)
    n, m = len(a), len(b)
    idx = np.arange(m + 1, dtype=np.int64)
    free = np.zeros(n + 1, dtype=bool) if free_rows is None else np.asarray(free_rows)
    prev = np.zeros(m + 1, dtype=np.int64) if (semi_global or free[0]) else idx.copy()
    for i in range(1, n + 1):
        cur = np.empty(m + 1, dtype=np.int64)
        cur[0] = prev[0] + 1
        cur[1:] = np.minimum(prev[1:] + 1, prev[:-1] + (b != a[i - 1]))
        if free[i]:
            cur = np.minimum.accumulate(cur)
        else:
            cur = np.minimum.accumulate(cur - idx) + idx
        prev = cur
    if semi_global:
        end = int(np.argmin(prev))
        return int(prev[end]), end
    return int(prev[m]), m


# --------------------------------------------------------------------------
# Normalisation
# --------------------------------------------------------------------------

def collapse(text: str) -> str:
    return re.sub(r"\s+", " ", unicodedata.normalize("NFC", text)).strip()


def reference_string(text: str) -> tuple[str, int]:
    """Normalised reference with GAP sentinels; returns (string, gap count)."""
    marked, gaps = MARKER.subn(GAP, unicodedata.normalize("NFC", text))
    s = re.sub(r"\s+", " ", marked)
    s = re.sub(r" ?" + GAP + r" ?", GAP, s).strip()
    return s, gaps


def strip_gaps(s: str) -> tuple[str, np.ndarray]:
    """Remove GAP sentinels; return text and the free-insertion row mask."""
    chars, free = [], [False]
    for ch in s:
        if ch == GAP:
            free[-1] = True
        else:
            chars.append(ch)
            free.append(False)
    return "".join(chars), np.array(free, dtype=bool)


def word_tokens(text: str, normalise=None) -> tuple[list[str], np.ndarray]:
    """Reference words and the free-insertion mask over words.

    A word that contains a marker (e.g. ``Geschäftszeiche[REDACTED]``) is
    dropped entirely and becomes a gap: its visible fragment cannot be scored
    against the full OCR word.
    """
    marked = re.sub(r"\s+", " ", MARKER.sub(GAP, unicodedata.normalize("NFC", text))).strip()
    words, free = [], [False]
    for token in marked.split(" "):
        if GAP in token:
            free[-1] = True
            continue
        if normalise:
            token = normalise(token)
        if token:
            words.append(token)
            free.append(False)
    return words, np.array(free, dtype=bool)


PUNCT = ".,;:!?()[]\"'„“”‚‘’«»-–—/"


def bag(text: str) -> list[str]:
    tokens = []
    for t in text.lower().split():
        t = t.strip(PUNCT)
        if t:
            tokens.append(t)
    return tokens


def normalised_wer(ref_text: str, hyp: str) -> tuple[int, int]:
    """WER on lower-cased, punctuation-stripped tokens (gaps kept)."""
    words, free = word_tokens(ref_text, lambda t: t.lower().strip(PUNCT))
    vocab: dict[str, int] = {}
    ids = lambda ws: [vocab.setdefault(w, len(vocab)) for w in ws]
    d, _ = levenshtein(ids(words), ids(bag(hyp)), free)
    return d, len(words)


def error_rate(ref_text: str, hyp: str, lower: bool) -> dict:
    ref_s, _ = reference_string(ref_text)
    if lower:
        ref_s, hyp = ref_s.lower(), hyp.lower()
    ref_chars, free = strip_gaps(ref_s)
    cer_d, _ = levenshtein(ref_chars, hyp, free)
    ref_words, wfree = word_tokens(ref_text, str.lower if lower else None)
    vocab: dict[str, int] = {}
    ids = lambda ws: [vocab.setdefault(w, len(vocab)) for w in ws]
    wer_d, _ = levenshtein(ids(ref_words), ids(hyp.split()), wfree)
    return {"ref_chars": len(ref_chars), "char_edits": cer_d,
            "cer": round(cer_d / len(ref_chars), 4) if ref_chars else None,
            "ref_words": len(ref_words), "word_edits": wer_d,
            "wer": round(wer_d / len(ref_words), 4) if ref_words else None}


def kendall_tau(values: list[int]) -> float | None:
    n = len(values)
    if n < 3:
        return None
    concordant = discordant = 0
    for i in range(n):
        for j in range(i + 1, n):
            if values[j] > values[i]:
                concordant += 1
            elif values[j] < values[i]:
                discordant += 1
    total = n * (n - 1) / 2
    return round((concordant - discordant) / total, 4)


def lis_length(values: list[int]) -> int:
    import bisect

    tails: list[int] = []
    for v in values:
        k = bisect.bisect_left(tails, v)
        if k == len(tails):
            tails.append(v)
        else:
            tails[k] = v
    return len(tails)


def find(needle: str, haystack: str) -> tuple[float, int]:
    """Best substring similarity (1 - edits/len) and end position in haystack."""
    if not needle:
        return 0.0, -1
    if needle in haystack:
        return 1.0, haystack.index(needle) + len(needle)
    if not haystack:
        return 0.0, -1
    dist, end = levenshtein(needle, haystack, semi_global=True)
    return round(1 - dist / len(needle), 4), end


# --------------------------------------------------------------------------
# Inputs
# --------------------------------------------------------------------------

def reference_pages(dataset: Path, doc_id: str) -> dict[int, str]:
    path = dataset / "b1_text" / f"{doc_id}.txt"
    if not path.is_file():
        return {}
    text = path.read_text(encoding="utf-8")
    parts = PAGE_SPLIT.split(text)
    return {int(parts[i]): parts[i + 1] for i in range(1, len(parts) - 1, 2)}


def load_batch(dataset: Path, batch_id: str) -> tuple[Path, dict, dict[str, dict[int, dict]]]:
    batch = dataset / "runs" / "ocr_batches" / batch_id
    plan = json.loads((batch / "plan.json").read_text(encoding="utf-8"))
    with (batch / "status.csv").open(encoding="utf-8", newline="") as stream:
        rows = list(csv.DictReader(stream))
    pages: dict[str, dict[int, dict]] = {}
    for row in rows:
        if row["status"] == "success":
            pages.setdefault(row["document_id"], {})[int(row["page_no"])] = json.loads(
                (batch / row["record"]).read_text(encoding="utf-8"))
    return batch, plan, pages


# --------------------------------------------------------------------------
# Page metrics
# --------------------------------------------------------------------------

def ngrams(tokens: list[str], n: int = 5) -> Counter:
    return Counter(tuple(tokens[i:i + n]) for i in range(len(tokens) - n + 1))


def reading_order(ref_text: str, ocr_text: str) -> dict:
    hyp = collapse(ocr_text)
    lines = []
    for line in ref_text.splitlines():
        clean = collapse(MARKER.sub(" ", line))
        if len(clean) >= 15:
            lines.append(clean[:60])
    positions = []
    for line in lines:
        sim, end = find(line, hyp)
        if sim >= SIM_CORRUPTED:
            positions.append(end)
    matched = len(positions)
    return {"ref_lines": len(lines), "matched_lines": matched,
            "kendall_tau": kendall_tau(positions),
            "lines_out_of_order": matched - lis_length(positions) if matched else 0}


def garbled_lines(ocr_text: str) -> int:
    """OCR lines that collapsed into fragments: >= 5 tokens, >= 60 % of length <= 2."""
    count = 0
    for line in ocr_text.splitlines():
        tokens = [t for t in line.split() if t.strip(PUNCT)]
        if len(tokens) >= 5 and sum(len(t.strip(PUNCT)) <= 2 for t in tokens) >= 0.6 * len(tokens):
            count += 1
    return count


def page_metrics(ref_text: str, ocr_text: str, reliability: dict | None = None) -> dict:
    """Page metrics; ``reliability`` overrides ``RELIABILITY`` (same keys)."""
    rule = RELIABILITY if reliability is None else reliability
    ref_s, gaps = reference_string(ref_text)
    hyp = collapse(ocr_text)
    cs, ci = error_rate(ref_text, hyp, False), error_rate(ref_text, hyp, True)
    ref_bag = bag(ref_s.replace(GAP, " "))
    hyp_bag = bag(hyp)
    rc, hc = Counter(ref_bag), Counter(hyp_bag)
    common = sum((rc & hc).values())
    missing, extra = len(ref_bag) - common, len(hyp_bag) - common
    # Lower bound of the normalised WER from the bag of words: every missing
    # reference token needs a deletion or substitution, whatever the order.
    bow_error = missing / len(ref_bag) if ref_bag else None
    wer_norm_edits, wer_norm_words = normalised_wer(ref_text, hyp)
    wer_norm = wer_norm_edits / wer_norm_words if wer_norm_words else None
    rn, hn = ngrams(ref_bag), ngrams(hyp_bag)
    duplicated = sum(c - max(rn.get(g, 0), 1) for g, c in hn.items()
                     if c >= 2 and c > rn.get(g, 0))
    words = max(1, cs["ref_words"])
    reliable = (cs["ref_chars"] >= rule["min_ref_chars"]
                and 100 * gaps / words <= rule["max_gaps_per_100_words"])
    order = reading_order(ref_text, ocr_text)
    return {
        "ref_chars": cs["ref_chars"], "ocr_chars": len(hyp), "ref_gaps": gaps,
        "char_edits": cs["char_edits"], "cer": cs["cer"],
        "char_edits_ci": ci["char_edits"], "cer_ci": ci["cer"],
        "ref_words": cs["ref_words"], "word_edits": cs["word_edits"], "wer": cs["wer"],
        "word_edits_ci": ci["word_edits"], "wer_ci": ci["wer"],
        "ref_tokens": len(ref_bag), "ocr_tokens": len(hyp_bag), "common_tokens": common,
        "token_recall": round(common / len(ref_bag), 4) if ref_bag else None,
        "token_precision": round(common / len(hyp_bag), 4) if hyp_bag else None,
        "missing_tokens": missing, "extra_tokens": extra,
        "duplicated_5gram_excess": duplicated,
        "bow_error": round(bow_error, 4) if bow_error is not None else None,
        "wer_norm": round(wer_norm, 4) if wer_norm is not None else None,
        "order_excess": (round(wer_norm - bow_error, 4)
                         if wer_norm is not None and bow_error is not None else None),
        **order,
        "garbled_lines": garbled_lines(ocr_text),
        "reliable": reliable,
    }


# --------------------------------------------------------------------------
# Checkboxes, handwriting, critical information
# --------------------------------------------------------------------------

def checkbox_items(ref_pages: dict[int, str]) -> list[dict]:
    items = []
    for page_no, text in sorted(ref_pages.items()):
        for line in text.splitlines():
            for m in CHECKBOX.finditer(line):
                option = collapse(MARKER.sub(" ", line[m.end():]))
                items.append({"page": page_no, "checked": m.group(1) in "xX",
                              "option_text": option[:50]})
    return items


def _prefix_token(hyp: str, start: int) -> str:
    before = hyp[max(0, start - 8):start].strip()
    return before.split(" ")[-1] if before else ""


def checkbox_analysis(items: list[dict], ocr_pages: dict[int, str]) -> list[dict]:
    out = []
    for n, item in enumerate(items, 1):
        hyp = collapse(ocr_pages.get(item["page"], ""))
        option = item["option_text"]
        sim, end = find(option, hyp) if len(option) >= 4 else (0.0, -1)
        present = sim >= SIM_CORRUPTED
        prefix = _prefix_token(hyp, end - len(option)) if present else ""
        if not present:
            state = "option_missing"
        elif prefix in CHECKED_GLYPHS:
            state = "checked_glyph" if item["checked"] else "checked_glyph_on_unchecked_box"
        elif prefix in UNCHECKED_GLYPHS:
            state = "unchecked_glyph" if not item["checked"] else "unchecked_glyph_on_checked_box"
        else:
            state = "no_state_glyph"
        recoverable = state in ("checked_glyph", "unchecked_glyph")
        out.append({**item, "box": n, "option_similarity": sim, "option_present": present,
                    "ocr_prefix_token": prefix, "state_signal": state,
                    "state_recoverable": recoverable})
    return out


def handwriting_analysis(ref_pages: dict[int, str], ocr_pages: dict[int, str]) -> list[dict]:
    out = []
    for page_no, text in sorted(ref_pages.items()):
        hyp = collapse(ocr_pages.get(page_no, ""))
        for m in HANDWRITTEN.finditer(text):
            value = collapse(m.group(1))
            if value.upper() == "UNREADABLE":
                continue  # unreadable handwriting: nothing to compare
            sim, _ = find(value, hyp) if value else (0.0, -1)
            out.append({"page": page_no, "value": value, "similarity": sim,
                        "status": "exact" if sim == 1.0 else
                        "corrupted" if sim >= SIM_CORRUPTED else "missing"})
    return out


def _spaceless(s: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFC", s))


def _field_strings(value) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [s for v in value for s in _field_strings(v)]
    if isinstance(value, dict):
        return [s for v in value.values() for s in _field_strings(v)]
    return [str(value)]


def critical_items(ref_pages: dict[int, str], expected: dict,
                   fields: tuple[str, ...] = REFERENCE_FIELDS,
                   patterns: dict | None = None) -> list[dict]:
    """Unique critical atoms from the reference text and approved ``fields``.

    ``patterns`` ({kind: compiled regex}) overrides ``CRITICAL_PATTERNS``.
    """
    patterns = CRITICAL_PATTERNS if patterns is None else patterns
    items: dict[tuple[str, str], dict] = {}

    def add(kind, value, source, page=None):
        key = (kind, _spaceless(value).lower() if kind in ("duration", "immediacy")
               else _spaceless(value))
        entry = items.setdefault(key, {"kind": kind, "value": collapse(value),
                                       "ref_text_count": 0, "pages": set(), "fields": set()})
        if source == "text":
            entry["ref_text_count"] += 1
            entry["pages"].add(page)
        else:
            entry["fields"].add(source)

    for page_no, text in sorted(ref_pages.items()):
        clean = MARKER.sub(" ", text)
        for kind, pattern in patterns.items():
            for m in pattern.finditer(clean):
                add(kind, m.group(0), "text", page_no)
    data = (expected or {}).get("extracted_data") or {}
    for field in fields:
        for s in _field_strings(data.get(field)):
            for kind, pattern in patterns.items():
                for m in pattern.finditer(s):
                    add(kind, m.group(0), field)
    out = []
    for (kind, key), entry in sorted(items.items()):
        entry["pages"] = ";".join(str(p) for p in sorted(entry["pages"]))
        entry["fields"] = ";".join(sorted(entry["fields"]))
        entry["key"] = key
        out.append(entry)
    return out


def anchored(value: str, ref_page: str, ocr_page: str, width: int = 24) -> dict:
    """Locate ``value`` via its left context on the same page; read OCR there.

    Returns the OCR string at the anchored position (``anchored_ocr``) and its
    similarity with the value, or ``anchor_found=False`` if the context
    itself is not recognisable in the OCR page.
    """
    ref = collapse(MARKER.sub(" ", ref_page))
    pos = ref.find(collapse(value))
    if pos < 0:
        return {"anchor_found": None}
    context = ref[max(0, pos - width):pos].strip()
    if len(context) < 8:
        context = ref[pos + len(collapse(value)):pos + len(collapse(value)) + width].strip()
        side = "right"
    else:
        side = "left"
    hyp = collapse(ocr_page)
    sim, end = find(context, hyp)
    if sim < SIM_CORRUPTED or len(context) < 8:
        return {"anchor_found": False, "anchor_side": side}
    n = len(collapse(value))
    if side == "left":
        window = hyp[end:end + n + 6].strip()
    else:
        start = max(0, end - len(context))
        window = hyp[max(0, start - n - 6):start].strip()
    best, _ = find(_spaceless(value), _spaceless(window)) if window else (0.0, -1)
    return {"anchor_found": True, "anchor_side": side, "anchored_ocr": window,
            "anchored_similarity": best}


def critical_analysis(items: list[dict], ocr_text: str, ref_full: str,
                      ref_pages: dict[int, str] | None = None,
                      ocr_pages: dict[int, str] | None = None,
                      model_char_limit: int | None = None) -> list[dict]:
    limit = MODEL_CHAR_LIMIT if model_char_limit is None else model_char_limit
    hyp = _spaceless(ocr_text)
    hyp_ci = hyp.lower()
    model_hyp = collapse(ocr_text)[:limit]
    model_hyp_sl = _spaceless(model_hyp)
    ref_model = _spaceless(collapse(MARKER.sub(" ", ref_full))[:limit])
    out = []
    for item in items:
        key = item["key"]
        ci = item["kind"] in ("duration", "immediacy")
        target = hyp_ci if ci else hyp
        count = target.count(key)
        if count:
            sim, status = 1.0, "exact"
        else:
            sim, _ = find(key, target)
            status = "corrupted" if sim >= SIM_CORRUPTED else "missing"
        in_ref_text = item["ref_text_count"] > 0
        model_target = model_hyp_sl.lower() if ci else model_hyp_sl
        ref_target = ref_model.lower() if ci else ref_model
        anchor = {}
        if status != "exact" and not in_ref_text:
            # Only in an approved field value, not in the transcribed pages 1-10
            # (content beyond the page limit or a paraphrase): not an OCR item.
            status = "not_in_reference_text_p1_10"
        if status != "exact" and in_ref_text and ref_pages and ocr_pages:
            page = int(item["pages"].split(";")[0])
            anchor = anchored(item["value"], ref_pages.get(page, ""), ocr_pages.get(page, ""))
            if anchor.get("anchor_found"):
                a_sim = anchor["anchored_similarity"]
                status = ("exact_at_anchor" if a_sim == 1.0 else
                          "corrupted" if a_sim >= 0.6 else "missing_or_garbled")
            elif anchor.get("anchor_found") is False:
                status = "context_not_recognised"
        out.append({
            "kind": item["kind"], "value": item["value"], "pages": item["pages"],
            "reference_fields": item["fields"], "ref_text_count": item["ref_text_count"],
            "in_reference_text_p1_10": in_ref_text, "ocr_count": count,
            "similarity": sim, "status": status,
            "within_model_limit_ocr": key in model_target if status == "exact" else None,
            "within_model_limit_reference": key in ref_target if in_ref_text else None,
            "count_shortfall": max(0, item["ref_text_count"] - count) if in_ref_text else None,
            "fuzzy_document_similarity": sim,
            "anchor_found": anchor.get("anchor_found"),
            "anchored_ocr": anchor.get("anchored_ocr"),
            "anchored_similarity": anchor.get("anchored_similarity"),
        })
    return out


# --------------------------------------------------------------------------
# Historical comparison
# --------------------------------------------------------------------------

def historical_join(records: list[dict]) -> str:
    """Re-create ``datasets/e2_28/run_ocr.py``'s text join from page records."""
    from bs4 import BeautifulSoup

    pages = []
    for r in records:
        text = "\n".join(p["text"] for p in r["paragraphs"] if p.get("text"))
        if not text.strip():
            text = BeautifulSoup(r["html"], "lxml").get_text("\n")
        pages.append(text)
    return "\n\n".join(pages)


def historical_comparison(dataset: Path, doc: dict, records: list[dict],
                          new_text: str | None) -> dict:
    path = dataset / "ocr_text" / f"{doc['document_id']}.txt"
    old = path.read_text(encoding="utf-8") if path.is_file() else None
    row = {"document_id": doc["document_id"], "variant": doc["variant"],
           "historical_input": doc["original_path"],
           "current_input": doc.get("input_path"),
           "same_input_file": doc.get("input_path") == doc["original_path"],
           "historical_chars": len(old) if old is not None else None,
           "current_chars": len(new_text) if new_text is not None else None}
    if old is None or new_text is None:
        row["result"] = "not_comparable"
        return row
    rejoined = historical_join(records)
    if old == new_text:
        row["result"] = "identical"
    elif old == rejoined:
        row["result"] = "identical_ocr_different_join"
    elif collapse(old) == collapse(new_text):
        row["result"] = "whitespace_only"
    else:
        row["result"] = "content_differs"
        a, b = collapse(old), collapse(new_text)
        if len(a) * len(b) <= 2.5e9:
            d, _ = levenshtein(a, b)
            row["char_edits_vs_historical"] = d
            row["relative_difference"] = round(d / max(1, len(a)), 4)
        old_lines = Counter(line.strip() for line in old.splitlines() if line.strip())
        new_lines = Counter(line.strip() for line in new_text.splitlines() if line.strip())
        row["lines_only_historical"] = sum((old_lines - new_lines).values())
        row["lines_only_current"] = sum((new_lines - old_lines).values())
    return row


def historical_durations(dataset: Path) -> dict[str, list[float]]:
    out: dict[str, list[float]] = {}
    log = dataset / "ocr_run.log"
    if not log.is_file():
        return out
    current = None
    for line in log.read_text(encoding="utf-8", errors="replace").splitlines():
        m = re.match(r"Processing (E2_\d+)", line)
        if m:
            current = m.group(1)
            continue
        m = re.search(r"docling=([\d.]+)s .*paragraphs=(\d+)", line)
        if m and current:
            out.setdefault(current, []).append(float(m.group(1)))
    return out


# --------------------------------------------------------------------------
# Main analysis
# --------------------------------------------------------------------------

def _write_csv(path: Path, rows: list[dict]) -> None:
    fields: list[str] = []
    for row in rows:
        for key in row:
            if key not in fields:
                fields.append(key)
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def _agg(rows: list[dict], edits: str, total: str) -> float | None:
    t = sum(r[total] for r in rows)
    return round(sum(r[edits] for r in rows) / t, 4) if t else None


def _macro(rows: list[dict], key: str) -> float | None:
    values = [r[key] for r in rows if r.get(key) is not None]
    return round(statistics.mean(values), 4) if values else None


def analyse(dataset: Path, batch_id: str, out: Path | None = None) -> dict:
    dataset = dataset.resolve()
    batch, plan, pages = load_batch(dataset, batch_id)
    out = out or dataset / "reports" / "ocr_evaluation" / batch_id
    out.mkdir(parents=True, exist_ok=True)
    hist_durations = historical_durations(dataset)
    page_rows, doc_rows, box_rows, crit_rows, hw_rows, hist_rows = [], [], [], [], [], []
    for doc in plan["documents"]:
        doc_id = doc["document_id"]
        recs = pages.get(doc_id, {})
        ref = reference_pages(dataset, doc_id)
        ocr_by_page = {n: r["page_text"] for n, r in recs.items()}
        complete = bool(doc["pages"]) and set(recs) == set(doc["pages"])
        text_path = batch / "document_text" / f"{doc_id}.txt"
        doc_text = text_path.read_text(encoding="utf-8") if text_path.is_file() else None
        for n in doc["pages"]:
            r = recs.get(n)
            row = {"document_id": doc_id, "variant": doc["variant"], "page": n,
                   "ocr_status": "success" if r else "failed",
                   "paragraphs": len(r["paragraphs"]) if r else None,
                   "fallback_html": r["fallback_html"] if r else None,
                   "empty_page": (not r["page_text"].strip()) if r else None,
                   "duration_s": r["duration_s"] if r else None,
                   "has_reference": n in ref}
            if r and n in ref:
                row.update(page_metrics(ref[n], r["page_text"]))
            page_rows.append(row)
        scored = [p for p in page_rows if p["document_id"] == doc_id and "cer" in p
                  and p["cer"] is not None]
        ref_full = "\n".join(ref[n] for n in sorted(ref))
        expected_path = dataset / "expected" / f"{doc_id}.json"
        expected = (json.loads(expected_path.read_text(encoding="utf-8"))
                    if expected_path.is_file() else {})
        if complete:
            for b in checkbox_analysis(checkbox_items(ref), ocr_by_page):
                box_rows.append({"document_id": doc_id, **b})
            for h in handwriting_analysis(ref, ocr_by_page):
                hw_rows.append({"document_id": doc_id, **h})
            for c in critical_analysis(critical_items(ref, expected), doc_text or "", ref_full,
                                       ref, ocr_by_page):
                crit_rows.append({"document_id": doc_id, **c})
        hist_rows.append(historical_comparison(
            dataset, doc, [recs[n] for n in sorted(recs)] if complete else [],
            doc_text if complete else None))
        collapsed_len = len(collapse(doc_text)) if doc_text is not None else None
        ref_collapsed = len(collapse(MARKER.sub(" ", ref_full))) if ref else None
        durations = [recs[n]["duration_s"] for n in recs]
        doc_rows.append({
            "document_id": doc_id, "original_filename": doc["original_filename"],
            "variant": doc["variant"], "upload_accepted": doc["upload_gate"]["accepted"],
            "upload_rejection": "; ".join(doc["upload_gate"]["reasons"]),
            "input_total_pages": doc.get("input_total_pages"),
            "original_total_pages": doc.get("original_total_pages"),
            "pages_converted": len(recs), "pages_planned": len(doc["pages"]),
            "pages_beyond_limit": doc.get("pages_beyond_limit"),
            "reference_pages": len(ref), "ocr_complete": complete,
            "empty_pages": sum(1 for n in recs if not recs[n]["page_text"].strip()),
            "fallback_pages": sum(1 for n in recs if recs[n]["fallback_html"]),
            "pages_scored": len(scored),
            "pages_reliable": sum(1 for p in scored if p["reliable"]),
            "cer": _agg(scored, "char_edits", "ref_chars"),
            "cer_ci": _agg(scored, "char_edits_ci", "ref_chars"),
            "wer_ci": _agg(scored, "word_edits_ci", "ref_words"),
            "token_recall": (round(sum(p["common_tokens"] for p in scored)
                                   / sum(p["ref_tokens"] for p in scored), 4)
                             if scored and sum(p["ref_tokens"] for p in scored) else None),
            "token_precision": (round(sum(p["common_tokens"] for p in scored)
                                      / sum(p["ocr_tokens"] for p in scored), 4)
                                if scored and sum(p["ocr_tokens"] for p in scored) else None),
            "duplicated_5gram_excess": sum(p["duplicated_5gram_excess"] for p in scored),
            "garbled_lines": sum(p["garbled_lines"] for p in scored),
            "lines_out_of_order": sum(p["lines_out_of_order"] for p in scored),
            "matched_lines": sum(p["matched_lines"] for p in scored),
            "text_chars": len(doc_text) if doc_text is not None else None,
            "model_chars_before_limit": collapsed_len,
            "truncated_at_model_limit": (collapsed_len > MODEL_CHAR_LIMIT
                                         if collapsed_len is not None else None),
            "reference_model_chars": ref_collapsed,
            "reference_truncated": (ref_collapsed > MODEL_CHAR_LIMIT
                                    if ref_collapsed is not None else None),
            "duration_s": round(sum(durations), 2) if durations else None,
            "historical_duration_s": (round(sum(hist_durations[doc_id]), 2)
                                      if doc_id in hist_durations else None),
        })
    reliable = [p for p in page_rows if p.get("reliable")]
    scored = [p for p in page_rows if p.get("cer") is not None]
    durations = [p["duration_s"] for p in page_rows if p["duration_s"] is not None]

    def view(rows):
        return {"pages": len(rows),
                "cer_micro": _agg(rows, "char_edits", "ref_chars"),
                "cer_ci_micro": _agg(rows, "char_edits_ci", "ref_chars"),
                "wer_micro": _agg(rows, "word_edits", "ref_words"),
                "wer_ci_micro": _agg(rows, "word_edits_ci", "ref_words"),
                "cer_macro": _macro(rows, "cer"), "wer_ci_macro": _macro(rows, "wer_ci"),
                "cer_median": (round(statistics.median(r["cer"] for r in rows), 4)
                               if rows else None),
                "token_recall_micro": (round(sum(r["common_tokens"] for r in rows)
                                             / sum(r["ref_tokens"] for r in rows), 4)
                                       if rows else None),
                "token_precision_micro": (round(sum(r["common_tokens"] for r in rows)
                                                / sum(r["ocr_tokens"] for r in rows), 4)
                                          if rows and sum(r["ocr_tokens"] for r in rows)
                                          else None),
                "duplicated_5gram_excess": sum(r["duplicated_5gram_excess"] for r in rows),
                "lines_out_of_order": sum(r["lines_out_of_order"] for r in rows),
                "matched_lines": sum(r["matched_lines"] for r in rows),
                "ref_lines": sum(r["ref_lines"] for r in rows)}

    by_variant = {v: view([p for p in reliable if p["variant"] == v])
                  for v in sorted({p["variant"] for p in reliable})}
    metrics = {
        "batch_id": batch_id,
        "reference": "b1_text (prepared transcription; not independently established ground truth)",
        "reliability_rule": RELIABILITY,
        "model_char_limit": MODEL_CHAR_LIMIT,
        "pages_planned": sum(len(d["pages"]) for d in plan["documents"]),
        "pages_converted": sum(1 for p in page_rows if p["ocr_status"] == "success"),
        "pages_failed": sum(1 for p in page_rows if p["ocr_status"] != "success"),
        "empty_pages": sum(1 for p in page_rows if p.get("empty_page")),
        "fallback_pages": sum(1 for p in page_rows if p.get("fallback_html")),
        "all_scored_pages": view(scored),
        "reliable_pages": view(reliable),
        "reliable_by_variant": by_variant,
        "unreliable_pages": [f"{p['document_id']} p{p['page']}" for p in scored
                             if not p["reliable"]],
        "checkboxes": {"total": len(box_rows),
                       "checked": sum(1 for b in box_rows if b["checked"]),
                       "unchecked": sum(1 for b in box_rows if not b["checked"]),
                       "documents": sorted({b["document_id"] for b in box_rows}),
                       "by_state_signal": dict(Counter(b["state_signal"] for b in box_rows)),
                       "state_recoverable": sum(1 for b in box_rows if b["state_recoverable"])},
        "handwriting": dict(Counter(h["status"] for h in hw_rows)),
        "critical": {kind: dict(Counter(c["status"] for c in crit_rows if c["kind"] == kind))
                     for kind in CRITICAL_PATTERNS},
        "critical_in_reference_text": dict(Counter(
            c["status"] for c in crit_rows if c["in_reference_text_p1_10"])),
        "historical": dict(Counter(h["result"] for h in hist_rows)),
        "duration": {"total_s": round(sum(durations), 1),
                     "per_page_median_s": round(statistics.median(durations), 2)
                     if durations else None,
                     "per_page_max_s": max(durations) if durations else None,
                     "hardware": plan["fingerprint"].get("hardware")},
    }
    _write_csv(out / "pages.csv", page_rows)
    _write_csv(out / "documents.csv", doc_rows)
    _write_csv(out / "checkboxes.csv", box_rows)
    _write_csv(out / "handwriting.csv", hw_rows)
    _write_csv(out / "critical_items.csv", crit_rows)
    _write_csv(out / "historical_comparison.csv", hist_rows)
    rx_json = json.dumps(metrics, ensure_ascii=False, indent=2) + "\n"
    (out / "metrics.json").write_text(rx_json, encoding="utf-8")
    return metrics


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("batch_id")
    parser.add_argument("--dataset", type=Path, default=rx.DEFAULT_DATASET)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    metrics = analyse(args.dataset, args.batch_id, args.output)
    print(json.dumps({k: metrics[k] for k in ("pages_converted", "reliable_pages",
                                              "checkboxes", "critical", "historical")},
                     ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
