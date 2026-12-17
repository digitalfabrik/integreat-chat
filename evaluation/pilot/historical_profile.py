"""Local profile of the historical experiments (kept out of version control).

The historical analysis and review scripts (README section 15) reproduce
experiments on one protected dataset. Everything specific to that dataset and
those runs (dataset folder, batch IDs, document sets, expected sizes,
fingerprints) lives in a local JSON file, not in the code:

- ``$BCEVAL_HISTORICAL_PROFILE`` if set, otherwise
- ``evaluation/datasets/historical_profile.json`` (git-ignored, like all data
  below ``evaluation/datasets/``).

Example (all keys optional; a script fails with ``ProfileError`` when it needs
a missing key)::

    {"format": "bescheidcheck-historical-profile", "version": 1,
     "dataset": "<folder below evaluation/datasets/ or an absolute path>",
     "b1": {"main_batches": {"supported": "<batch>", "unsupported": "<batch>"},
            "historical_batch": "<batch>", "expected_fingerprint": {...}},
     "extractor_v2": {"baseline_batches": [...], "duplicate_batches": [...]},
     "extractor_v2_2_full": {"focused_documents": [...], "excluded_documents": [...],
                             "expected": {"documents": 0, "runs": 0, "rows": 0,
                                          "groups": {"supported": 0}}},
     "ocr_downstream": {"baseline_classifier_batch": "<batch>",
                        "expected": {"documents": 0, "rows": 0},
                        "corrections": "<score-corrections file, relative to the dataset>"},
     "local_tests": {...}}

The supported module (``bceval``) never reads this file: it takes the dataset
and all run identifiers from its arguments and configurations.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

FORMAT = "bescheidcheck-historical-profile"
EVALUATION = Path(__file__).resolve().parents[1]
DEFAULT_PATH = EVALUATION / "datasets" / "historical_profile.json"
NOT_CONFIGURED = EVALUATION / "datasets" / "_historical_dataset_not_configured"


class ProfileError(LookupError):
    """The local historical profile is missing or lacks a required entry."""


def path() -> Path:
    """Location of the profile file."""
    env = os.environ.get("BCEVAL_HISTORICAL_PROFILE")
    return Path(env) if env else DEFAULT_PATH


def load() -> dict:
    """The profile, or ``{}`` when no profile file exists."""
    p = path()
    if not p.is_file():
        return {}
    data = json.loads(p.read_text(encoding="utf-8"))
    if data.get("format") != FORMAT:
        raise ProfileError(f"{p}: not a {FORMAT} file")
    return data


def get(dotted: str, default: object = None) -> object:
    """Value at a dotted key (``"b1.main_batches"``), or ``default``."""
    node: object = load()
    for part in dotted.split("."):
        if not isinstance(node, dict) or part not in node:
            return default
        node = node[part]
    return node


def require(dotted: str) -> object:
    """Value at a dotted key; raises ``ProfileError`` when it is missing."""
    marker = object()
    value = get(dotted, marker)
    if value is marker:
        raise ProfileError(f"historical analyses need '{dotted}' in the local profile "
                           f"{path()} (see historical_profile.py)")
    return value


def dataset() -> Path:
    """Dataset folder of the historical experiments.

    Without a profile this is a placeholder path that does not exist, so the
    scripts can be imported (tests) but refuse to run on data.
    """
    name = get("dataset")
    if not name:
        return NOT_CONFIGURED
    p = Path(str(name))
    return p if p.is_absolute() else EVALUATION / "datasets" / p
