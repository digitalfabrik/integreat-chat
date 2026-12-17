"""Repository data protection for the evaluation module (#518).

Checks the repository-level ignore rules (``evaluation/.gitignore``), not the
local ``.git/info/exclude``: confidential evaluation data must be ignored,
reusable code and synthetic fixtures must stay eligible, and no tracked file
below ``evaluation/`` may match the ignore rules (catches ``git add -f``).
"""
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]

CONFIDENTIAL = [
    "evaluation/datasets/example_set/expected/DOC_001.json",
    "evaluation/datasets/example_set/documents/DOC_001.pdf",
    "evaluation/datasets/example_set/ocr_text/DOC_001.txt",
    "evaluation/datasets/example_set/runs/ocr_batches/x/pages/DOC_001/p01_a1.json",
    "evaluation/datasets/example_set/reports/ocr_evaluation/OCR_BASELINE_REPORT.md",
    "evaluation/datasets/new_dataset/manifest.csv",
    "evaluation/datasets/example_set/regression/s3_reproduction_20261204/reproduce.py",
    "evaluation/datasets/example_set/regression/s3_reproduction_20261204/output/extraction_v2.2/results.json",
    "evaluation/pilot/documents/scan.png",
    "evaluation/pilot/responses/doc.json",
    "evaluation/pilot/runs/batch/response.json",
    "evaluation/pilot/reviews/doc.json",
    "evaluation/pilot/backups/old/compare.py",
    "evaluation/pilot/FINDINGS.md",
    "evaluation/pilot/dublin_001.txt",
    "evaluation/pilot/upload.pdf",
    "evaluation/pilot/tests/real_case.json",
    "evaluation/scratch.csv",
    "evaluation/datasets/walkthrough_v2/reports/private/errors.csv",
    "evaluation/fixtures/synthetic_s6_live/live_smoke_c_stdout.txt",
]

ELIGIBLE = [
    "evaluation/.gitignore",
    "evaluation/README.md",
    "evaluation/datasets/README.md",
    "evaluation/pilot/matching.py",
    "evaluation/pilot/tests/test_compare.py",
    "evaluation/pilot/EVALUATION_RULES.md",
    "evaluation/pilot/METRICS.md",
    "evaluation/pilot/eval_extraction.py",
    "evaluation/pilot/tests/test_eval_library.py",
    "evaluation/fixtures/synthetic_v1_runs/overlay/runs/extractor_b1/SYN-A1_r1/response.json",
    "evaluation/fixtures/synthetic_v1_runs/expected_metrics.json",
    "evaluation/pilot/extractor_probes.json",
    "evaluation/fixtures/synthetic_v1/expected/DOC_1.json",
    "evaluation/fixtures/synthetic_v1/documents/DOC_1.pdf",
    "evaluation/pilot/bceval.py",
    "evaluation/pilot/eval_offline.py",
    "evaluation/pilot/pr_scope.py",
    "evaluation/fixtures/synthetic_v2/originals/brief_eins.pdf",
    "evaluation/fixtures/synthetic_v2/walkthrough/walkthrough.sh",
]


def git(*args: str, stdin: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(ROOT), *args], input=stdin,
                          capture_output=True, text=True, check=False)


def ignored(paths: list[str]) -> set[str]:
    """Paths matched by the ignore rules (--no-index: also for tracked paths)."""
    result = git("check-ignore", "--no-index", "--stdin", stdin="\n".join(paths))
    if result.returncode not in (0, 1):  # 0: some ignored, 1: none ignored
        raise RuntimeError(f"git check-ignore failed: {result.stderr}")
    return set(result.stdout.split())


@unittest.skipUnless(shutil.which("git") and (ROOT / ".git").exists(),
                     "requires a git checkout")
class TestRepositorySafety(unittest.TestCase):
    def test_confidential_paths_are_ignored(self):
        self.assertEqual(sorted(set(CONFIDENTIAL) - ignored(CONFIDENTIAL)), [])

    def test_code_docs_and_synthetic_fixtures_stay_eligible(self):
        self.assertEqual(sorted(ignored(ELIGIBLE)), [])

    def test_no_tracked_evaluation_file_matches_ignore_rules(self):
        tracked = [p for p in git("ls-files", "evaluation").stdout.split("\n") if p]
        if not tracked:
            self.skipTest("no tracked evaluation files")
        self.assertEqual(sorted(ignored(tracked)), [],
                         "tracked files below evaluation/ match the ignore rules")


    def test_indexed_configuration_has_placeholder_credentials_only(self):
        """The staged/tracked integreat-chat.ini must never carry a real credential
        (read-only check of the current index)."""
        sys.path.insert(0, str(ROOT / "evaluation" / "pilot"))
        import pr_scope
        index = Path(git("rev-parse", "--git-path", "index").stdout.strip())
        index = index if index.is_absolute() else ROOT / index
        self.assertEqual(pr_scope.tracked_config_placeholders(index), [])

    def test_proposed_file_set_in_isolated_index(self):
        """The proposed tracked set (HEAD + untracked, not ignored files) passes all
        checks; the user's index is not changed; force-adding is caught."""
        sys.path.insert(0, str(ROOT / "evaluation" / "pilot"))
        import pr_scope
        before = git("diff", "--cached", "--name-only").stdout
        result = pr_scope.run_checks()
        self.assertEqual(git("diff", "--cached", "--name-only").stdout, before)
        failed = {k: v for k, v in result["checks"].items() if not v["ok"]}
        self.assertEqual(failed, {})


if __name__ == "__main__":
    unittest.main()
