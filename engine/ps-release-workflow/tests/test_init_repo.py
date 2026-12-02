"""init_repo: opts a repo into ps-release-workflow + installs global routing rule."""
import json
from pathlib import Path

import pytest

from scripts.init_repo import init_repo, AlreadyInitializedError, ROUTING_MARKER


def test_creates_release_json(tmp_repo: Path):
    init_repo(tmp_repo)
    rel = json.loads((tmp_repo / ".release.json").read_text())
    assert rel == {"version": "1.0", "in_progress": False, "started_at": None, "started_by": None}


def test_creates_backlog_folders_and_catalogs(tmp_repo: Path):
    init_repo(tmp_repo)
    assert (tmp_repo / ".claude" / "idea_backlog" / "_catalog.json").read_text().strip() == "[]"
    assert (tmp_repo / ".claude" / "refined_backlog" / "_catalog.json").read_text().strip() == "[]"


def test_extends_gitignore(tmp_repo: Path):
    init_repo(tmp_repo)
    gi = (tmp_repo / ".gitignore").read_text()
    assert ".claude/state/" in gi
    assert ".claude/worktrees/" in gi


def test_installs_routing_convention_to_global_claude_md(tmp_repo: Path, monkeypatch, tmp_path: Path):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "CLAUDE.md").write_text("# my rules\n\nfoo\n")
    init_repo(tmp_repo)
    content = (tmp_path / ".claude" / "CLAUDE.md").read_text()
    assert ROUTING_MARKER in content
    assert "ps-release-workflow routing convention" in content


def test_routing_install_idempotent(tmp_repo: Path, monkeypatch, tmp_path: Path):
    """Running init twice does not duplicate the routing section."""
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "CLAUDE.md").write_text("# my rules\n")
    init_repo(tmp_repo)
    first = (tmp_path / ".claude" / "CLAUDE.md").read_text()
    # Second init on a different repo — should not re-append.
    repo2 = tmp_repo.parent / "repo2"
    import subprocess
    repo2.mkdir()
    subprocess.run(["git", "init"], cwd=repo2, check=True, capture_output=True)
    subprocess.run(["git", "checkout", "-b", "main"], cwd=repo2, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@test"], cwd=repo2, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo2, check=True)
    (repo2 / "README.md").write_text("x")
    subprocess.run(["git", "add", "."], cwd=repo2, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo2, check=True, capture_output=True)
    init_repo(repo2)
    second = (tmp_path / ".claude" / "CLAUDE.md").read_text()
    assert first == second  # untouched on second init


def test_refuses_if_already_initialized(tmp_repo: Path):
    init_repo(tmp_repo)
    with pytest.raises(AlreadyInitializedError):
        init_repo(tmp_repo)


def test_commits_the_opt_in(tmp_repo: Path):
    init_repo(tmp_repo)
    import subprocess
    log = subprocess.run(["git", "log", "--oneline"], cwd=tmp_repo, capture_output=True, text=True)
    assert "ps-release-workflow" in log.stdout.lower()


def test_help_does_not_initialize(tmp_repo, tmp_path):
    """`init_repo.py --help` must print usage and leave the repo un-opted-in."""
    import subprocess, sys
    from pathlib import Path
    script = Path(__file__).resolve().parent.parent / "scripts" / "init_repo.py"
    home = tmp_path / "_home2"
    home.mkdir()

    proc = subprocess.run([sys.executable, str(script), "--help"], cwd=tmp_repo,
                          env={"HOME": str(home), "PATH": "/usr/bin:/bin"},
                          capture_output=True, text=True)

    assert proc.returncode == 0
    assert "usage:" in proc.stdout.lower()
    assert not (tmp_repo / ".release.json").exists(), "--help opted the repo in"


def test_scaffolds_valid_team_org_json(tmp_repo: Path):
    import subprocess, sys
    init_repo(tmp_repo)
    org_path = tmp_repo / ".claude" / "team-org.json"
    assert org_path.is_file()
    org = json.loads(org_path.read_text())
    assert org["unfilled"] is True
    assert ".claude/team-org.json" in org["integrator"]["owns"]
    validator = Path(__file__).resolve().parents[3] / "skills" / "wave-team" / "scripts" / "validate_org.py"

    proc_strict = subprocess.run(
        [sys.executable, str(validator), "validate", str(org_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_strict.returncode == 2
    assert "unfilled" in proc_strict.stderr

    proc_allow = subprocess.run(
        [sys.executable, str(validator), "validate", "--allow-unfilled", str(org_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_allow.returncode == 0, proc_allow.stderr


def test_scaffold_team_org_autodetects_top_level_dirs(tmp_repo: Path):
    import subprocess, sys
    (tmp_repo / "app").mkdir()
    (tmp_repo / "app" / "main.py").write_text("print('hi')\n")
    (tmp_repo / "pkg").mkdir()
    (tmp_repo / "pkg" / "lib.py").write_text("x = 1\n")
    (tmp_repo / "CLAUDE.md").write_text("# rules\n")
    subprocess.run(["git", "add", "."], cwd=tmp_repo, check=True)
    subprocess.run(["git", "commit", "-m", "add dirs"], cwd=tmp_repo, check=True, capture_output=True)

    init_repo(tmp_repo)
    org_path = tmp_repo / ".claude" / "team-org.json"
    org = json.loads(org_path.read_text())
    assert org["lanes"][0]["owns"] == ["app/**", "pkg/**"]

    validator = Path(__file__).resolve().parents[3] / "skills" / "wave-team" / "scripts" / "validate_org.py"
    proc = subprocess.run(
        [sys.executable, str(validator), "validate", "--allow-unfilled", "--repo-root", str(tmp_repo), str(org_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_preserves_existing_team_org_json(tmp_repo: Path):
    org_path = tmp_repo / ".claude" / "team-org.json"
    org_path.parent.mkdir(parents=True, exist_ok=True)
    sentinel = '{"custom": true}\n'
    org_path.write_text(sentinel)
    init_repo(tmp_repo)
    assert org_path.read_text() == sentinel


def test_skips_team_org_when_legacy_agent_org_exists(tmp_repo: Path):
    legacy = tmp_repo / "docs" / "studio" / "agent-org.json"
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_text('{"legacy": true}\n')
    init_repo(tmp_repo)
    assert not (tmp_repo / ".claude" / "team-org.json").exists()
