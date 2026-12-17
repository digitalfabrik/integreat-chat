"""Proposed file set of the Evaluation PR and its safety checks (#518, S8).

Two sources are checked; neither is ever written to:

* **The proposed set**, built in an *isolated temporary Git index*
  (``GIT_INDEX_FILE``): the index of ``HEAD`` plus every untracked, not ignored
  file below ``evaluation/``, added with ``--intent-to-add`` (no file content
  is written to the object store).
* **The user's real staging area**, read only (``git diff --cached``, staged
  blobs via ``git show :path``). A file can be staged with ``git add -f``
  despite the ignore rules, or staged with content that differs from the
  working tree; only the real index shows that.

Checks (exit code 1 if any fails):

1. no proposed or staged path matches the ignore rules
   (``git check-ignore --no-index``: also catches force-added files);
2. every proposed Evaluation path is inside the publishable allowlist, and
   every staged path is inside the PR scope (allowlist + ``PR_EXTRA``);
3. document and image files only inside the synthetic fixtures;
4. no proposed file (working tree) and no staged blob contains a configured
   credential (compared in memory, never printed) or a local home path;
5. ``integreat-chat.ini`` is never part of the PR scope, and its staged and
   committed (``HEAD``) versions hold placeholder credentials only;
6. self-test: a canary path force-added to a second temporary index is
   reported by check 1 (the canary file is created and removed again).

A real credential in the *working-tree* configuration is not a failure of the
proposed set (the file is outside the PR), but it is reported under
``release_blockers``: one ``git add -A`` would stage it.

Prints the inventory and the results as JSON (or Markdown). No network, no
model request, nothing staged or committed.

Usage (project root): python evaluation/pilot/pr_scope.py [--markdown]
"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import eval_credentials as ecr

ROOT = Path(__file__).resolve().parents[2]
EVALUATION_PATHS = ("evaluation",)
CONFIG_NAME = "integreat-chat.ini"
# Publishable Evaluation content (explicit allowlist; everything else refused).
ALLOWLIST = (
    "evaluation/.gitignore", "evaluation/README.md", "evaluation/datasets/README.md",
    "evaluation/pilot/*.py", "evaluation/pilot/tests/*.py", "evaluation/pilot/*.md",
    "evaluation/pilot/extractor_probes*.json", "evaluation/fixtures/*",
)
# Files outside evaluation/ that belong to the Evaluation PR.
PR_EXTRA = ("pyproject.toml", "AGENTS.md")
DOCUMENT_SUFFIXES = (".pdf", ".png", ".jpg", ".jpeg", ".heic", ".webp", ".tif", ".tiff",
                     ".docx", ".doc")
# Supported reusable modules (import closure of bceval.py) vs historical tools.
SUPPORTED = {
    "bceval", "dataset_spec", "evaluate", "eval_results", "eval_extraction",
    "eval_classification", "eval_ocr", "eval_assessments", "eval_stats", "eval_store",
    "eval_review", "eval_migrate", "eval_compare", "eval_report", "eval_runner", "eval_e2e",
    "eval_llm_trace", "eval_offline", "eval_credentials", "matching", "pr_scope",
    "score_corrections", "historical_profile",
    # production wrappers used by eval_runner, also historical command lines
    "run_classifier_batch", "run_extractor", "run_ocr_batch",
    # metric helpers imported by the evaluators, also historical analyses
    "classifier_baseline_analysis", "ocr_quality_analysis",
}
REPRODUCTION = {"b1_analysis", "compare", "ocr_downstream_analysis"}  # S1 golden harness


def git(*args: str, index: Path | None = None, stdin: str | None = None,
        check: bool = True, binary: bool = False) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env.pop("GIT_INDEX_FILE", None)
    if index is not None:
        env["GIT_INDEX_FILE"] = str(index)
    result = subprocess.run(["git", "-C", str(ROOT), *args], input=stdin, env=env,
                            capture_output=True, text=not binary, check=False)
    if check and result.returncode != 0:
        err = result.stderr if not binary else result.stderr.decode(errors="replace")
        raise RuntimeError(f"git {' '.join(args)} failed: {err.strip()}")
    return result


def config_files() -> list[Path]:
    """The configuration files the production settings read."""
    return [Path("/etc") / CONFIG_NAME, ROOT / CONFIG_NAME]


def user_index() -> Path:
    path = Path(git("rev-parse", "--git-path", "index").stdout.strip())
    return path if path.is_absolute() else ROOT / path


def index_digest() -> str:
    index = user_index()
    return hashlib.sha256(index.read_bytes()).hexdigest() if index.exists() else "absent"


def temporary_index(tmp: Path, name: str, extra_force: list[str] | None = None) -> Path:
    """HEAD + untracked, not ignored Evaluation files (intent-to-add)."""
    index = tmp / name
    git("read-tree", "HEAD", index=index)
    new = [p for p in git("ls-files", "--others", "--exclude-standard", "--",
                          *EVALUATION_PATHS).stdout.splitlines() if p]
    if new:
        git("add", "--intent-to-add", "--", *new, index=index)
    if extra_force:
        git("add", "--intent-to-add", "--force", "--", *extra_force, index=index)
    return index


def ignored(paths: list[str]) -> set[str]:
    if not paths:
        return set()
    result = git("check-ignore", "--no-index", "--stdin", stdin="\n".join(paths),
                 check=False)
    if result.returncode not in (0, 1):
        raise RuntimeError(result.stderr)
    return set(result.stdout.splitlines())


def in_pr_scope(path: str) -> bool:
    return path in PR_EXTRA or any(fnmatch.fnmatch(path, a) for a in ALLOWLIST)


def category(path: str) -> str:
    if path.startswith("evaluation/pilot/tests/"):
        return "evaluation tests"
    if path.startswith("evaluation/fixtures/") or fnmatch.fnmatch(
            path, "evaluation/pilot/extractor_probes*.json"):
        return "synthetic fixtures"
    if path.endswith(".md"):
        return "documentation"
    if path == "evaluation/.gitignore":
        return "repository configuration"
    if fnmatch.fnmatch(path, "evaluation/pilot/*.py"):
        stem = Path(path).stem
        if stem in SUPPORTED:
            return "evaluation implementation (supported)"
        if stem in REPRODUCTION:
            return "historical tools required for reproduction"
        return "historical tools (kept, superseded)"
    return "other"


def configured_credentials() -> list[str]:
    """Credential values of the local configuration (memory only)."""
    return ecr.configured_credentials(config_files())


def _config_keys_not_placeholder(text: str, source: str) -> list[str]:
    return [key for key, _ in ecr.credential_entries(text, source)]


def tracked_config_placeholders(index: Path | None = None) -> list[str]:
    """Credential keys of ``integreat-chat.ini`` in an index that are not placeholders.

    ``index=None`` reads the user's real staging area (read only).
    """
    shown = git("show", f":{CONFIG_NAME}", index=index, check=False)
    if shown.returncode != 0:
        return []
    return _config_keys_not_placeholder(shown.stdout, f"staged {CONFIG_NAME}")


def head_config_placeholders() -> list[str]:
    shown = git("show", f"HEAD:{CONFIG_NAME}", check=False)
    if shown.returncode != 0:
        return []
    return _config_keys_not_placeholder(shown.stdout, f"HEAD {CONFIG_NAME}")


def staged_changes() -> list[str]:
    """Paths staged in the user's index (added, copied, modified, renamed, type changed)."""
    out = git("diff", "--cached", "--name-only", "--diff-filter=ACMRT", "-z").stdout
    return sorted(p for p in out.split("\0") if p)


def staged_blob(path: str) -> bytes:
    return git("show", f":{path}", binary=True, check=False).stdout


def proposed_changes() -> list[str]:
    """New (untracked, not ignored) Evaluation files and modified tracked files."""
    new = git("ls-files", "--others", "--exclude-standard", "--",
              *EVALUATION_PATHS).stdout.splitlines()
    modified = git("diff", "--name-only", "HEAD").stdout.splitlines()  # working tree vs HEAD
    return sorted({p for p in new + modified if p})


def _content_hits(items: list[tuple[str, bytes]], secrets: list[str]) -> tuple[list, list]:
    home = str(Path.home()).encode()
    cred = [p for p, data in items if any(s.encode() in data for s in secrets)]
    paths = [p for p, data in items if home in data]
    return cred, paths


def _self_test(tmp: Path) -> bool:
    canary_dir = ROOT / "evaluation" / "datasets" / "_pr_scope_canary"
    canary = canary_dir / "confidential.json"
    canary_dir.mkdir(parents=True, exist_ok=True)
    try:
        canary.write_text("{}", encoding="utf-8")
        rel = canary.relative_to(ROOT).as_posix()
        forced = temporary_index(tmp, "index_forced", [rel])
        listed = git("ls-files", "--", *EVALUATION_PATHS, index=forced).stdout.splitlines()
        return rel in listed and rel in ignored(listed)
    finally:
        canary.unlink(missing_ok=True)
        canary_dir.rmdir()


def run_checks() -> dict:
    secrets = configured_credentials()
    staged = staged_changes()
    with tempfile.TemporaryDirectory(prefix="pr_scope_") as tmp:
        tmp = Path(tmp)
        index = temporary_index(tmp, "index")
        evaluation = [p for p in git("ls-files", "--", *EVALUATION_PATHS,
                                     index=index).stdout.splitlines() if p]
        changes = proposed_changes()
        checks: dict[str, dict] = {}
        bad = sorted(ignored(evaluation))
        checks["no_path_matches_ignore_rules"] = {"ok": not bad, "paths": bad}
        bad = sorted(ignored(staged))
        checks["no_staged_path_matches_ignore_rules"] = {"ok": not bad, "paths": bad}
        outside = [p for p in evaluation if not any(fnmatch.fnmatch(p, a) for a in ALLOWLIST)]
        checks["evaluation_paths_in_allowlist"] = {"ok": not outside, "paths": outside}
        outside = [p for p in staged if not in_pr_scope(p)]
        checks["staged_paths_in_pr_scope"] = {
            "ok": not outside, "paths": outside,
            "note": "the staging area may hold only Evaluation PR files"}
        docs = [p for p in sorted(set(evaluation) | set(staged))
                if p.lower().endswith(DOCUMENT_SUFFIXES)
                and not p.startswith("evaluation/fixtures/")]
        checks["documents_only_in_synthetic_fixtures"] = {"ok": not docs, "paths": docs}
        working = [(p, (ROOT / p).read_bytes() if (ROOT / p).is_file() else b"")
                   for p in evaluation]
        blobs = [(p, staged_blob(p)) for p in staged]
        cred, home = _content_hits(working, secrets)
        scred, shome = _content_hits(blobs, secrets)
        checks["no_configured_credential_in_evaluation_files"] = {
            "ok": not cred, "paths": cred, "credentials_compared": len(secrets)}
        checks["no_configured_credential_in_staged_files"] = {
            "ok": not scred, "paths": scred, "credentials_compared": len(secrets)}
        checks["no_home_path_in_evaluation_files"] = {"ok": not home, "paths": home}
        checks["no_home_path_in_staged_files"] = {"ok": not shome, "paths": shome}
        checks["configuration_outside_pr_scope"] = {
            "ok": not in_pr_scope(CONFIG_NAME) and CONFIG_NAME not in evaluation}
        keys = tracked_config_placeholders(None)
        checks["staged_configuration_has_placeholder_credentials_only"] = {
            "ok": not keys, "keys": keys}
        keys = head_config_placeholders()
        checks["committed_configuration_has_placeholder_credentials_only"] = {
            "ok": not keys, "keys": keys}
        checks["self_test_force_added_file_is_caught"] = {"ok": _self_test(tmp)}
        inventory: dict[str, list[str]] = {}
        new_or_changed = set(changes)
        for p in evaluation:
            if p in new_or_changed:
                inventory.setdefault(category(p), []).append(p)
    blockers = []
    local = ROOT / CONFIG_NAME
    if local.is_file() and _config_keys_not_placeholder(
            local.read_text(encoding="utf-8"), CONFIG_NAME):
        blockers.append(f"{CONFIG_NAME} in the working tree holds a non-placeholder "
                        "credential: move it to /etc/integreat-chat.ini (or mark the file "
                        "skip-worktree) before any commit; commit explicit paths only")
    others = [c for c in changes if not c.startswith("evaluation/")]
    return {"ok": all(c["ok"] for c in checks.values()), "checks": checks,
            "inventory": {k: sorted(v) for k, v in sorted(inventory.items())},
            "pr_extra": [c for c in others if c in PR_EXTRA],
            "outside_pr_scope": [c for c in others if c not in PR_EXTRA],
            "staged": staged, "release_blockers": blockers}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--markdown", action="store_true", help="inventory as Markdown")
    args = parser.parse_args(argv)
    before = index_digest()
    try:
        result = run_checks()
    except (ecr.CredentialConfigError, RuntimeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    result["user_index_untouched"] = index_digest() == before
    result["ok"] = result["ok"] and result["user_index_untouched"]
    if args.markdown:
        for name, paths in result["inventory"].items():
            print(f"### {name} ({len(paths)})\n")
            print("\n".join(f"- `{p}`" for p in paths) + "\n")
        print("### Outside evaluation/, part of the Evaluation PR\n")
        print("\n".join(f"- `{p}`" for p in result["pr_extra"]) + "\n")
        print("### Outside the Evaluation PR (never stage with it)\n")
        print("\n".join(f"- `{p}`" for p in result["outside_pr_scope"]) + "\n")
        print(f"Staged now: {len(result['staged'])} file(s)\n")
        print("Checks: " + ", ".join(f"{k}={'ok' if v['ok'] else 'FAILED'}"
                                     for k, v in result["checks"].items()))
        print(f"User index untouched: {result['user_index_untouched']}")
        print("\nRelease blockers: " + ("; ".join(result["release_blockers"]) or "none"))
    else:
        json.dump(result, sys.stdout, indent=1)
        print()
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
