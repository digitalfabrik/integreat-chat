"""Conservative matching for pilot evaluation; no model calls."""
import json
from datetime import datetime
from typing import NamedTuple

# Version of the normalisation and comparison rules below. Increase it when a
# change can alter a field status; stored semantic assessments record it and
# are not reused across versions.
MATCHING_VERSION = 1
VALID = {"correct", "missing", "incorrect", "extra"}
FREE_TEXT = {"topic", "required_action", "deadline_text", "appointment", "legal_procedure"}
DATES = {"deadline_date"}
ABSENT = object()


class Kinds(NamedTuple):
    """Field sets that select a matching rule.

    ``free_text``: a scalar mismatch is ``unreviewed`` (semantic review needed);
    ``dates``: date normalisation; ``prose``: one final sentence period ignored.
    """

    free_text: frozenset
    dates: frozenset
    prose: frozenset


# Defaults: the E2 field sets these rules were written for (legacy behaviour).
DEFAULT_KINDS = Kinds(frozenset(FREE_TEXT), frozenset(DATES),
                      frozenset(FREE_TEXT | {"consequences", "requested_documents"}))


def kinds_for(fields: dict) -> Kinds:
    """Kinds from a dataset field description ({name: {"type", "matching"}})."""
    free = frozenset(f for f, s in fields.items() if s["matching"] == "free_text")
    dates = frozenset(f for f, s in fields.items() if s["matching"] == "date")
    lists = frozenset(f for f, s in fields.items() if s["matching"] == "list")
    return Kinds(free, dates, free | lists)


def empty(value):
    # False and 0 are values, not absent information.
    return value is None or value == "" or value == []


def key(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def normalize(field, value, kinds=DEFAULT_KINDS):
    if isinstance(value, list):
        return [normalize(field, item, kinds) for item in value]
    if isinstance(value, str):
        value = " ".join(value.split())
        # Ignore one final sentence period in prose fields only.
        # Preserve numeric endings, internal punctuation and ellipses.
        if field in kinds.prose and value.endswith("."):
            last_word = value[:-1].rsplit(" ", 1)[-1]
            if len(last_word) > 1 and last_word.isalpha():
                value = value[:-1]
        if field in kinds.dates:
            for pattern in ("%Y-%m-%d", "%d.%m.%Y", "%d/%m/%Y"):
                try:
                    return datetime.strptime(value, pattern).date().isoformat()  # noqa: DTZ007 - date only
                except ValueError:
                    pass
    return value


def same(field, left, right, kinds=DEFAULT_KINDS):
    return key(normalize(field, left, kinds)) == key(normalize(field, right, kinds))


def bound_review(expected, review):
    return bool(
        review
        and "reviewed_expected_value" in review
        and key(review["reviewed_expected_value"]) == key(expected)
        and "reviewed_actual_value" in review
    )


def list_scores(field, expected, actual, review, kinds=DEFAULT_KINDS):
    """One-to-one matching; never reuse old positions on a new list."""
    if not isinstance(actual, list):
        return None
    aliases = set()
    if bound_review(expected, review):
        old = review["reviewed_actual_value"]
        pairs = review.get("matches", [])
        if not isinstance(old, list):
            raise ValueError(f"{field}: reviewed list value must be a list")
        seen_e, seen_a = set(), set()
        for pair in pairs:
            if not isinstance(pair, list) or len(pair) != 2:
                raise ValueError(f"{field}: invalid reviewed pair")
            i, j = pair
            if (type(i) is not int or type(j) is not int
                    or not 0 <= i < len(expected) or not 0 <= j < len(old)
                    or i in seen_e or j in seen_a):
                raise ValueError(f"{field}: invalid or duplicate reviewed pair")
            seen_e.add(i)
            seen_a.add(j)
            aliases.add((key(normalize(field, expected[i], kinds)),
                         key(normalize(field, old[j], kinds))))

    edges = [
        [j for j, a in enumerate(actual)
         if same(field, e, a, kinds)
         or (key(normalize(field, e, kinds)), key(normalize(field, a, kinds))) in aliases]
        for e in expected
    ]
    matched = {}

    def augment(i, visited):
        for j in edges[i]:
            if j in visited:
                continue
            visited.add(j)
            if j not in matched or augment(matched[j], visited):
                matched[j] = i
                return True
        return False

    tp = sum(augment(i, set()) for i in range(len(expected)))
    return {"tp": tp, "fp": len(actual) - tp, "fn": len(expected) - tp}


def compare_field(field, expected, actual, review=None, kinds=DEFAULT_KINDS):
    if actual is ABSENT:
        return "missing"
    review = review or {}
    if bound_review(expected, review) and key(actual) == key(review["reviewed_actual_value"]):
        status = review.get("status")
        if status not in VALID | {"partial", "uncertain"}:
            raise ValueError(f"{field}: invalid reviewed status")
        return status

    # Reviewed alternatives apply only to the unchanged reference and a
    # previously correct field; list positions do not carry over.
    if bound_review(expected, review) and review.get("status") == "correct":
        if any(same(field, actual, value, kinds)
               for value in review.get("approved_actual_variants", [])):
            return "correct"
        if not isinstance(expected, list) and same(field, actual, review["reviewed_actual_value"],
                                                   kinds):
            return "correct"

    if empty(expected):
        return "correct" if empty(actual) else "extra"
    if empty(actual):
        return "missing"
    if isinstance(expected, list):
        if not isinstance(actual, list):
            return "incorrect"
        counts = list_scores(field, expected, actual, review, kinds)
        if counts["fp"] == counts["fn"] == 0:
            return "correct"
        if counts["tp"] and not counts["fp"] and counts["fn"]:
            return "partial"
        # Different wording may still express the same facts.
        return "unreviewed"
    if same(field, expected, actual, kinds):
        return "correct"
    return "unreviewed" if field in kinds.free_text else "incorrect"
