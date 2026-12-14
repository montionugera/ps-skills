import os
import subprocess
from pathlib import Path

from lib.pnpm_guard import check_pnpm_policy


def _git(repo: Path, *args: str) -> None:
    env = dict(os.environ, GIT_AUTHOR_NAME="T", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="T", GIT_COMMITTER_EMAIL="t@t")
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, env=env)


def _init_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    (repo / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")


def test_clean_pnpm_repo_passes(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    assert check_pnpm_policy(repo) == []


def test_blocks_new_package_lock_and_yarn_lock(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    _git(repo, "checkout", "-b", "feat/F-001")
    (repo / "package-lock.json").write_text("{}\n", encoding="utf-8")
    _git(repo, "add", "package-lock.json")
    _git(repo, "commit", "-m", "add npm lock")
    assert "forbidden_lockfile:package-lock.json" in check_pnpm_policy(repo)


def test_blocks_npm_ci_and_yarn_install_in_precheck_ci_docker(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    _git(repo, "checkout", "-b", "feat/F-002")
    (repo / "scripts").mkdir()
    (repo / "scripts" / "precheck.sh").write_text("#!/bin/bash\nnpm ci\n", encoding="utf-8")
    (repo / ".github" / "workflows").mkdir(parents=True)
    (repo / ".github" / "workflows" / "ci.yml").write_text("steps:\n  - run: yarn install\n", encoding="utf-8")
    (repo / "Dockerfile").write_text("FROM node:22\nRUN npm install -g pnpm\nRUN npm install\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "add cmd leaks")
    v = "\n".join(check_pnpm_policy(repo))
    assert "scripts/precheck.sh" in v
    assert ".github/workflows/ci.yml" in v
    assert "Dockerfile" in v
    assert "npm install -g pnpm" not in v


def test_exempt_marker_allows_exception(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / ".pnpm-exempt").write_text("approved\n", encoding="utf-8")
    (repo / "yarn.lock").write_text("# yarn\n", encoding="utf-8")
    assert check_pnpm_policy(repo) == []


def test_blocks_when_diff_noprefix_enabled(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    _git(repo, "config", "diff.noprefix", "true")
    _git(repo, "checkout", "-b", "feat/F-003")
    (repo / "scripts").mkdir()
    (repo / "scripts" / "precheck.sh").write_text("#!/bin/bash\nnpm ci\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "add leak with noprefix")
    v = "\n".join(check_pnpm_policy(repo))
    assert "scripts/precheck.sh" in v


def test_git_diff_error_fails_closed(tmp_path: Path, monkeypatch) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    real_run = subprocess.run

    def fake_run(cmd, *args, **kwargs):
        if isinstance(cmd, list) and "diff" in cmd:
            return subprocess.CompletedProcess(cmd, 128, stdout="", stderr="fatal: bad object")
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", fake_run)
    v = check_pnpm_policy(repo)
    assert any(item.startswith("pnpm_guard_git_error:") for item in v)


def test_blocks_when_diff_dst_prefix_custom_and_inline_comment(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    _git(repo, "config", "diff.dstPrefix", "z/")
    _git(repo, "checkout", "-b", "feat/F-004")
    (repo / ".github" / "workflows").mkdir(parents=True)
    (repo / ".github" / "workflows" / "ci.yml").write_text("steps:\n  - run: npm ci # npm-package-name\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "leak with dstPrefix and inline comment")
    v = "\n".join(check_pnpm_policy(repo))
    assert ".github/workflows/ci.yml" in v


def test_merge_base_exit_128_fails_closed(tmp_path: Path, monkeypatch) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    real_run = subprocess.run

    def fake_run(cmd, *args, **kwargs):
        if isinstance(cmd, list) and "merge-base" in cmd:
            return subprocess.CompletedProcess(cmd, 128, stdout="", stderr="fatal: bad object")
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", fake_run)
    v = check_pnpm_policy(repo)
    assert any("merge_base:exit=128" in item for item in v)


def test_head_probe_exit_128_fails_closed_while_unborn_repo_passes(tmp_path: Path, monkeypatch) -> None:
    unborn = tmp_path / "unborn"
    unborn.mkdir()
    _git(unborn, "init", "-b", "main")
    assert check_pnpm_policy(unborn) == []

    repo = tmp_path / "repo"
    _init_repo(repo)
    _git(repo, "checkout", "-b", "feat/F-005")
    (repo / ".github" / "workflows").mkdir(parents=True)
    (repo / ".github" / "workflows" / "ci.yml").write_text("steps:\n  - run: npm ci\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "leak")
    real_run = subprocess.run

    def fake_run(cmd, *args, **kwargs):
        if isinstance(cmd, list) and cmd[-3:] == ["--verify", "--quiet", "HEAD"]:
            return subprocess.CompletedProcess(cmd, 128, stdout="", stderr="fatal: bad HEAD")
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", fake_run)
    v = check_pnpm_policy(repo)
    assert any("rev_parse_head_probe:exit=128" in item for item in v)
