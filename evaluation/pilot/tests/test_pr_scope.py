"""Adversarial tests of the PR file-set checks (``pr_scope.py``, #518).

Every test builds a throwaway Git repository with the real
``evaluation/.gitignore`` and a configuration file, then tries one way of
getting confidential content into a commit. The real repository and its
staging area are never touched.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pr_scope

REAL_ROOT = Path(__file__).resolve().parents[3]
CANARY = "canary-credential-0123456789abcdef"
PLACEHOLDER_INI = "[LiteLLM]\nSERVER = http://localhost\nAPI_KEY = changeme\n"
REAL_INI = f"[LiteLLM]\nSERVER = http://localhost\nAPI_KEY = {CANARY}\n"

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="requires git")


def sh(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=test", "-c",
                           "user.email=test@example.invalid", *args],
                          check=True, capture_output=True, text=True).stdout


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    (root / "evaluation" / "pilot").mkdir(parents=True)
    (root / "evaluation" / "datasets").mkdir()
    shutil.copy(REAL_ROOT / "evaluation" / ".gitignore", root / "evaluation" / ".gitignore")
    (root / ".gitignore").write_text("*.secret\n", encoding="utf-8")
    (root / "evaluation" / "README.md").write_text("# Evaluation\n", encoding="utf-8")
    (root / "integreat-chat.ini").write_text(PLACEHOLDER_INI, encoding="utf-8")
    (root / "pyproject.toml").write_text("[project]\nname = 'x'\n", encoding="utf-8")
    sh(root, "init", "-q")
    sh(root, "add", ".")
    sh(root, "commit", "-q", "-m", "base")
    (root / "evaluation" / "pilot" / "tool.py").write_text("X = 1\n", encoding="utf-8")
    monkeypatch.setattr(pr_scope, "ROOT", root)
    # The real credential lives in a configuration outside the repository (as
    # /etc/integreat-chat.ini); the tracked file holds the placeholder.
    etc = tmp_path / "etc-integreat-chat.ini"
    etc.write_text(REAL_INI, encoding="utf-8")
    monkeypatch.setattr(pr_scope, "config_files",
                        lambda: [etc, root / "integreat-chat.ini"])
    monkeypatch.delenv("GIT_INDEX_FILE", raising=False)
    return root


def failed(result: dict) -> set[str]:
    return {k for k, v in result["checks"].items() if not v["ok"]}


def test_clean_proposed_set_passes(repo):
    result = pr_scope.run_checks()
    assert failed(result) == set()
    assert result["inventory"] == {"historical tools (kept, superseded)":
                                   ["evaluation/pilot/tool.py"]}
    assert result["release_blockers"] == []


def test_force_staged_confidential_file_is_caught(repo):
    path = repo / "evaluation" / "datasets" / "real" / "E_001.json"
    path.parent.mkdir(parents=True)
    path.write_text('{"name": "confidential"}', encoding="utf-8")
    sh(repo, "add", "-f", "evaluation/datasets/real/E_001.json")
    result = pr_scope.run_checks()
    assert result["checks"]["no_staged_path_matches_ignore_rules"]["paths"] == [
        "evaluation/datasets/real/E_001.json"]
    assert "staged_paths_in_pr_scope" in failed(result)


def test_force_staged_file_outside_evaluation_is_caught(repo):
    (repo / "keys.secret").write_text("x", encoding="utf-8")
    sh(repo, "add", "-f", "keys.secret")
    result = pr_scope.run_checks()
    assert {"no_staged_path_matches_ignore_rules", "staged_paths_in_pr_scope"} <= \
        failed(result)


def test_staged_configuration_with_credential_is_caught(repo):
    (repo / "integreat-chat.ini").write_text(REAL_INI, encoding="utf-8")
    sh(repo, "add", "integreat-chat.ini")
    result = pr_scope.run_checks()
    assert result["checks"]["staged_configuration_has_placeholder_credentials_only"][
        "keys"] == ["LiteLLM.api_key"]
    assert {"staged_paths_in_pr_scope", "no_configured_credential_in_staged_files"} <= \
        failed(result)
    assert CANARY not in repr(result)  # never printed


def test_working_tree_credential_is_a_blocker_not_a_pass(repo):
    (repo / "integreat-chat.ini").write_text(REAL_INI, encoding="utf-8")
    result = pr_scope.run_checks()
    assert failed(result) == set()  # the proposed set itself is clean ...
    assert len(result["release_blockers"]) == 1  # ... but the blocker is reported
    assert "integreat-chat.ini" in result["outside_pr_scope"]
    assert CANARY not in repr(result)


def test_committed_configuration_with_credential_is_caught(repo):
    (repo / "integreat-chat.ini").write_text(REAL_INI, encoding="utf-8")
    sh(repo, "commit", "-q", "-am", "oops")
    result = pr_scope.run_checks()
    assert "committed_configuration_has_placeholder_credentials_only" in failed(result)


def test_staged_content_differing_from_working_tree_is_scanned(repo):
    tool = repo / "evaluation" / "pilot" / "tool.py"
    tool.write_text(f"KEY = '{CANARY}'\n", encoding="utf-8")
    sh(repo, "add", "evaluation/pilot/tool.py")
    tool.write_text("X = 1\n", encoding="utf-8")  # working tree clean again
    result = pr_scope.run_checks()
    assert result["checks"]["no_configured_credential_in_staged_files"]["paths"] == [
        "evaluation/pilot/tool.py"]
    assert "no_configured_credential_in_evaluation_files" not in failed(result)


def test_untracked_evaluation_file_with_credential_or_home_path(repo):
    (repo / "evaluation" / "pilot" / "leak.py").write_text(
        f"A = '{CANARY}'\nB = '{Path.home()}/x'\n", encoding="utf-8")
    result = pr_scope.run_checks()
    assert {"no_configured_credential_in_evaluation_files",
            "no_home_path_in_evaluation_files"} <= failed(result)


def test_document_outside_fixtures_is_caught(repo):
    (repo / "evaluation" / "scan.pdf").write_bytes(b"%PDF-1.4\n")
    sh(repo, "add", "-f", "evaluation/scan.pdf")
    assert "documents_only_in_synthetic_fixtures" in failed(pr_scope.run_checks())


def test_staged_production_file_is_outside_pr_scope(repo):
    (repo / "app.py").write_text("print(1)\n", encoding="utf-8")
    sh(repo, "add", "app.py")
    result = pr_scope.run_checks()
    assert result["checks"]["staged_paths_in_pr_scope"]["paths"] == ["app.py"]
    sh(repo, "reset", "-q", "app.py")
    sh(repo, "add", "pyproject.toml")  # declared PR extra: allowed
    assert "staged_paths_in_pr_scope" not in failed(pr_scope.run_checks())


def test_user_index_is_never_changed(repo):
    sh(repo, "add", "evaluation/pilot/tool.py")
    before = pr_scope.index_digest()
    staged_before = sh(repo, "diff", "--cached", "--name-only")
    pr_scope.run_checks()
    assert pr_scope.index_digest() == before
    assert sh(repo, "diff", "--cached", "--name-only") == staged_before
    assert not (repo / "evaluation" / "datasets" / "_pr_scope_canary").exists()


def test_unreadable_configuration_is_an_error_not_a_pass(repo, monkeypatch):
    broken = repo / "broken.ini"
    broken.write_text(f"API_KEY = {CANARY}\n", encoding="utf-8")  # no section header
    monkeypatch.setattr(pr_scope, "config_files", lambda: [broken])
    with pytest.raises(pr_scope.ecr.CredentialConfigError) as caught:
        pr_scope.run_checks()
    assert CANARY not in str(caught.value)
