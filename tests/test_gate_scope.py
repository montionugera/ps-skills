"""Unit tests for scripts/gate_scope.py."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import gate_scope  # noqa: E402


def _init_git_repo(tmp_path: Path) -> Path:
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp_path, check=True)
    (tmp_path / "README.md").write_text("# init\n")
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=tmp_path, check=True)
    subprocess.run(["git", "update-ref", "refs/remotes/origin/main", "HEAD"], cwd=tmp_path, check=True)
    return tmp_path


def test_docs_config_only_fast_path():
    res = gate_scope.classify_files(
        ["CHANGELOG.md", ".gitignore", ".claude/team-org.json", "docs/superpowers/specs/foo.md", "docs/diagram.svg"]
    )
    assert res["docs_only"] is True
    assert res["full_mode"] is False
    assert res["run_vault_engine"] is False
    assert res["run_python"] is False
    assert res["run_react"] is False


def test_tested_markdown_files_do_not_take_docs_fast_path():
    for path in ("README.md", "skills/foo/SKILL.md", "engine/ps-release-workflow/docs/lifecycle.md"):
        res = gate_scope.classify_files([path])
        assert res["docs_only"] is False, path
        assert res["run_python"] is True, path
        assert res["run_vault_engine"] is False, path


def test_vault_engine_only_scope():
    res = gate_scope.classify_files(["tools/vault-engine/pkg/store/store.go", "docs/notes.md"])
    assert res["docs_only"] is False
    assert res["run_vault_engine"] is True
    assert res["run_python"] is False
    assert res["run_react"] is False


def test_go_mod_triggers_vault_engine():
    res = gate_scope.classify_files(["go.mod"])
    assert res["run_vault_engine"] is True
    assert res["run_python"] is False


def test_python_only_scope():
    res = gate_scope.classify_files(
        [
            ".release.json",
            ".claude/refined_backlog/_catalog.json",
            "engine/ps-release-workflow/scripts/ship.py",
            "skills/foo/SKILL.md",
            "tests/test_x.py",
            "scripts/ci.sh",
        ]
    )
    assert res["docs_only"] is False
    assert res["run_vault_engine"] is False
    assert res["run_python"] is True
    assert res["run_react"] is False


def test_unclassified_file_fails_closed():
    res = gate_scope.classify_files(["install.sh"])
    assert res["full_mode"] is True
    assert res["docs_only"] is False
    assert res["run_vault_engine"] is True
    assert res["run_python"] is True
    assert res["run_react"] is True


def test_empty_or_error_or_env_force_fails_closed():
    for res in (
        gate_scope.classify_files([]),
        gate_scope.classify_files(None, error_reason="bad ref"),
        gate_scope.classify_files(["README.md"], force_full=True),
    ):
        assert res["full_mode"] is True
        assert res["docs_only"] is False
        assert res["run_vault_engine"] is True
        assert res["run_python"] is True
        assert res["run_react"] is True


def test_compute_scope_env_overrides_and_git_diff(tmp_path: Path):
    repo = _init_git_repo(tmp_path)
    (repo / "docs").mkdir()
    (repo / "docs" / "note.md").write_text("hello\n")

    scope = gate_scope.compute_scope(repo, env={})
    assert scope["docs_only"] is True
    assert scope["changed_files"] == ["docs/note.md"]

    forced = gate_scope.compute_scope(repo, env={"GATE_FULL": "1"})
    assert forced["full_mode"] is True
    assert forced["docs_only"] is False

    forced2 = gate_scope.compute_scope(repo, env={"PRECHECK_FULL": "1"})
    assert forced2["full_mode"] is True
    assert forced2["docs_only"] is False

    missing_ref = gate_scope.compute_scope(repo, base_ref="origin/nonexistent", env={})
    assert missing_ref["full_mode"] is True
    assert missing_ref["run_vault_engine"] is True
    assert missing_ref["run_python"] is True


def test_run_docs_fast_path_checks_json_syntax(tmp_path: Path):
    (tmp_path / ".claude").mkdir()
    bad_json = tmp_path / ".claude" / "team-org.json"
    bad_json.write_text("{bad json")
    assert gate_scope.run_docs_fast_path(tmp_path, [".claude/team-org.json"]) != 0

    bad_json.write_text(json.dumps({"ok": True}))
    assert gate_scope.run_docs_fast_path(tmp_path, [".claude/team-org.json"]) == 0
