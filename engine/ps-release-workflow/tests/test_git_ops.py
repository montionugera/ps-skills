"""Test git subprocess wrappers."""
import os
import subprocess
from pathlib import Path

import pytest

from lib.git_ops import (
    add_worktree_new_branch, current_branch, branch_exists, is_dirty,
    commit_all, commit_paths, create_branch, GitError,
)


def test_current_branch(tmp_repo: Path):
    assert current_branch(tmp_repo) == "main"


def test_branch_exists(tmp_repo: Path):
    assert branch_exists(tmp_repo, "main")
    assert not branch_exists(tmp_repo, "nonexistent")


def test_is_dirty_clean(tmp_repo: Path):
    assert not is_dirty(tmp_repo)


def test_is_dirty_with_untracked(tmp_repo: Path):
    (tmp_repo / "newfile.txt").write_text("x")
    assert is_dirty(tmp_repo)


def test_is_dirty_with_staged(tmp_repo: Path):
    (tmp_repo / "newfile.txt").write_text("x")
    subprocess.run(["git", "add", "newfile.txt"], cwd=tmp_repo, check=True)
    assert is_dirty(tmp_repo)


def test_commit_all_creates_commit(tmp_repo: Path):
    (tmp_repo / "x.txt").write_text("y")
    commit_all(tmp_repo, "test commit")
    log = subprocess.run(["git", "log", "--oneline"], cwd=tmp_repo, capture_output=True, text=True)
    assert "test commit" in log.stdout


def test_create_branch(tmp_repo: Path):
    create_branch(tmp_repo, "feat/foo")
    assert branch_exists(tmp_repo, "feat/foo")


def _committed_files(repo: Path) -> list[str]:
    out = subprocess.run(["git", "show", "--name-status", "--format=", "HEAD"], cwd=repo,
                         check=True, capture_output=True, text=True).stdout
    return sorted(out.split("\n")[:-1])


def test_commit_paths_ignores_everything_else(tmp_repo: Path):
    (tmp_repo / "keep").mkdir()
    (tmp_repo / "keep" / "a.txt").write_text("a")
    (tmp_repo / "junk.txt").write_text("junk")
    assert commit_paths(tmp_repo, "msg", ["keep", "missing-path"]) is True
    assert _committed_files(tmp_repo) == ["A\tkeep/a.txt"]
    assert is_dirty(tmp_repo)


def test_commit_paths_leaves_prestaged_files_out(tmp_repo: Path):
    (tmp_repo / "keep.txt").write_text("a")
    (tmp_repo / "staged.txt").write_text("b")
    subprocess.run(["git", "add", "staged.txt"], cwd=tmp_repo, check=True)
    assert commit_paths(tmp_repo, "msg", ["keep.txt"]) is True
    assert _committed_files(tmp_repo) == ["A\tkeep.txt"]


def test_commit_paths_records_deletions(tmp_repo: Path):
    (tmp_repo / "README.md").unlink()
    assert commit_paths(tmp_repo, "msg", ["README.md"]) is True
    assert _committed_files(tmp_repo) == ["D\tREADME.md"]


def test_commit_paths_nothing_to_commit_returns_false(tmp_repo: Path):
    (tmp_repo / "junk.txt").write_text("junk")
    assert commit_paths(tmp_repo, "msg", ["keep"]) is False


def test_commit_paths_warns_once_naming_the_files_it_left(tmp_repo: Path, capsys):
    (tmp_repo / "keep.txt").write_text("a")
    (tmp_repo / "junk.txt").write_text("junk")
    (tmp_repo / "README.md").write_text("edited\n")
    commit_paths(tmp_repo, "msg", [tmp_repo / "keep.txt"])
    warnings = [line for line in capsys.readouterr().err.splitlines() if "WARNING" in line]
    assert len(warnings) == 1
    assert "2 unrelated" in warnings[0] and "README.md" in warnings[0] and "junk.txt" in warnings[0]
    assert "keep.txt" not in warnings[0]


def test_commit_paths_no_warning_when_nothing_else_is_dirty(tmp_repo: Path, capsys):
    (tmp_repo / "keep.txt").write_text("a")
    commit_paths(tmp_repo, "msg", ["keep.txt"])
    assert capsys.readouterr().err == ""


def test_commit_paths_treats_paths_literally_not_as_globs(tmp_repo: Path):
    (tmp_repo / "x*").write_text("own")
    (tmp_repo / "x1").write_text("someone else's")
    assert commit_paths(tmp_repo, "msg", ["x*"]) is True
    assert _committed_files(tmp_repo) == ["A\tx*"]


def test_commit_paths_warning_lists_at_most_ten_names(tmp_repo: Path, capsys):
    (tmp_repo / "keep.txt").write_text("a")
    for i in range(12):
        (tmp_repo / f"junk{i:02}.txt").write_text("junk")
    commit_paths(tmp_repo, "msg", ["keep.txt"])
    err = capsys.readouterr().err
    assert "12 unrelated" in err and "(+2 more)" in err and "junk11.txt" not in err


def test_commit_paths_skips_hooks_unless_verify(tmp_repo: Path):
    hook = tmp_repo / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    (tmp_repo / "a.txt").write_text("a")
    assert commit_paths(tmp_repo, "msg", ["a.txt"]) is True
    (tmp_repo / "b.txt").write_text("b")
    with pytest.raises(GitError):
        commit_paths(tmp_repo, "msg", ["b.txt"], verify=True)


def test_add_worktree_copies_ignored_caches_and_excludes_claude_state(tmp_repo: Path):
    import shutil
    if not shutil.which("wt"):
        pytest.skip("wt (worktrunk) not installed")

    (tmp_repo / ".gitignore").write_text("node_modules/\ngraft/\n.claude/state/\n")
    commit_all(tmp_repo, "chore: add gitignore")

    nm = tmp_repo / "node_modules" / "pkg"
    nm.mkdir(parents=True)
    (nm / "index.js").write_text("module.exports = 42;\n")

    graft_dir = tmp_repo / "graft"
    graft_dir.mkdir(parents=True)
    (graft_dir / "graph.json").write_text("{}\n")

    state_dir = tmp_repo / ".claude" / "state"
    state_dir.mkdir(parents=True)
    (state_dir / "claims.json").write_text('{"F-001": "main"}\n')

    wt_path = tmp_repo.parent / "wt-warm-cache"
    add_worktree_new_branch(tmp_repo, wt_path, "feat/warm-cache", "main")

    assert (wt_path / "node_modules" / "pkg" / "index.js").read_text() == "module.exports = 42;\n"
    assert (wt_path / "graft" / "graph.json").is_file()
    assert not (wt_path / ".claude" / "state" / "claims.json").exists()
    assert not is_dirty(wt_path)


_STUB_WT = """#!{python}
import shutil, subprocess, sys
from pathlib import Path
if {fail}:
    sys.exit(1)
target = Path(sys.argv[sys.argv.index("-C") + 1])
src = Path(subprocess.run(["git", "-C", str(target), "worktree", "list", "--porcelain"],
                          capture_output=True, text=True, check=True).stdout.splitlines()[0].split(" ", 1)[1])
listed = subprocess.run(["git", "ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--directory"],
                        cwd=src, capture_output=True, text=True, check=True).stdout
for entry in filter(None, listed.split("\\0")):
    s, d = src / entry.rstrip("/"), target / entry.rstrip("/")
    d.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(s, d, dirs_exist_ok=True) if s.is_dir() else shutil.copy2(s, d)
"""

_LEAKS = (
    "secrets/.env.auth.prod", "secrets/.rebuild-prod-secrets.json", "foo.key", "cert.pem", ".env.prod",
    "packages/swift/.build/debug/Mod.swiftmodule", "sub/deep.key", "deploy/secrets/token.prod",
    "sub/Cert.PEM", "sub/Client_Secret.json", "sub/conf.prod/settings.yaml", "sub/Secrets/token",
)


def _repo_with_secrets(repo: Path) -> None:
    def write(rel: str, text: str = "x\n") -> None:
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text)

    write(".gitignore", "node_modules/\ngraft/\n.claude/state/\nsecrets/\n*.prod\n*.key\n*.pem\n"
                        "*secret*.json\n.build/\nsub/\n")
    for rel in ("example.secret.json", "config/app.key", "deploy/secrets/README.md"):
        write(rel, "tracked\n")
    subprocess.run(["git", "add", "-f", ".gitignore", "example.secret.json", "config/app.key",
                    "deploy/secrets/README.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "tracked look-alikes"], cwd=repo, check=True)
    for rel in _LEAKS:
        write(rel)
    write("node_modules/pkg/index.js", "module.exports = 42;\n")
    write("node_modules/pkg/test/fixture.pem")
    write("graft/graph.json", "{}\n")


def _assert_no_leaks_and_caches_kept(wt_path: Path) -> None:
    assert [rel for rel in _LEAKS if (wt_path / rel).exists()] == []
    assert not (wt_path / "secrets").exists()
    assert not (wt_path / "packages" / "swift" / ".build").exists()
    for rel in ("example.secret.json", "config/app.key", "deploy/secrets/README.md"):
        assert (wt_path / rel).read_text() == "tracked\n"
    assert (wt_path / "node_modules" / "pkg" / "index.js").is_file()
    assert (wt_path / "node_modules" / "pkg" / "test" / "fixture.pem").is_file()
    assert (wt_path / "graft" / "graph.json").is_file()
    assert not is_dirty(wt_path)


def _stub_wt(tmp_path: Path, monkeypatch, fail: bool = False) -> None:
    import sys
    bin_dir = tmp_path / "stub-bin"
    bin_dir.mkdir()
    stub = bin_dir / "wt"
    stub.write_text(_STUB_WT.format(python=sys.executable, fail=fail))
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")


def test_wt_default_excludes_cover_secrets_and_swift_build():
    from lib.git_ops import _WT_DEFAULT_EXCLUDES
    for pattern in ("secrets/", "*.prod", ".env*.prod", "*.key", "*.pem", "*secret*.json", ".build/"):
        assert f'"{pattern}"' in _WT_DEFAULT_EXCLUDES


def test_seed_strips_secrets_a_leaky_wt_copied(tmp_repo: Path, tmp_path: Path, monkeypatch):
    _repo_with_secrets(tmp_repo)
    _stub_wt(tmp_path, monkeypatch)
    wt_path = tmp_repo.parent / "wt-stub"
    add_worktree_new_branch(tmp_repo, wt_path, "feat/stub", "main")
    _assert_no_leaks_and_caches_kept(wt_path)


def test_seed_with_real_wt_never_copies_secrets_or_swift_build(tmp_repo: Path):
    import shutil
    if not shutil.which("wt"):
        pytest.skip("wt (worktrunk) not installed")
    _repo_with_secrets(tmp_repo)
    wt_path = tmp_repo.parent / "wt-real"
    add_worktree_new_branch(tmp_repo, wt_path, "feat/real", "main")
    _assert_no_leaks_and_caches_kept(wt_path)


def test_seed_survives_a_failing_wt(tmp_repo: Path, tmp_path: Path, monkeypatch):
    _repo_with_secrets(tmp_repo)
    _stub_wt(tmp_path, monkeypatch, fail=True)
    wt_path = tmp_repo.parent / "wt-fail"
    add_worktree_new_branch(tmp_repo, wt_path, "feat/fail", "main")
    assert (wt_path / "example.secret.json").read_text() == "tracked\n"
    assert not (wt_path / "foo.key").exists()


def test_seed_warns_instead_of_failing_when_a_secret_cannot_be_removed(
    tmp_repo: Path, tmp_path: Path, monkeypatch, capsys
):
    if os.geteuid() == 0:
        pytest.skip("root ignores read-only directory modes")
    _repo_with_secrets(tmp_repo)
    (tmp_repo / "sub" / "ro").mkdir()
    (tmp_repo / "sub" / "ro" / "app.key").write_text("k\n")
    (tmp_repo / "sub" / "ro").chmod(0o555)
    _stub_wt(tmp_path, monkeypatch)
    wt_path = tmp_repo.parent / "wt-ro"
    try:
        add_worktree_new_branch(tmp_repo, wt_path, "feat/ro", "main")
        assert "could not strip" in capsys.readouterr().err
        assert not (wt_path / "foo.key").exists()
        assert (wt_path / "example.secret.json").read_text() == "tracked\n"
    finally:
        for ro in (tmp_repo / "sub" / "ro", wt_path / "sub" / "ro"):
            if ro.exists():
                ro.chmod(0o755)


def _macho(filetype: int, magic: bytes = b"\xcf\xfa\xed\xfe", order: str = "little") -> bytes:
    return magic + b"\0" * 8 + filetype.to_bytes(4, order) + b"\0" * 48


def _elf(e_type: int) -> bytes:
    return b"\x7fELF\x02\x01" + b"\0" * 10 + e_type.to_bytes(2, "little") + b"\0" * 46


def _fat(slice_bytes: bytes) -> bytes:
    return b"\xca\xfe\xba\xbe" + (1).to_bytes(4, "big") + b"\0" * 8 + (64).to_bytes(4, "big") + b"\0" * 44 + slice_bytes


_MACHO = _macho(2)
_BINARIES = {  # rel path -> (bytes, mode, stripped?)
    "joy-companion": (_MACHO, 0o755, True),
    "runner/joy-runner": (_elf(2), 0o755, True),
    "server": (_macho(2, b"\xfe\xed\xfa\xcf", "big"), 0o755, True),
    "pie": (_elf(3), 0o755, True),
    "universal": (_fat(_MACHO), 0o755, True),
    "ignored-bin/app": (_MACHO, 0o755, False),
    "Pods/SwiftLint/swiftlint": (_MACHO, 0o755, False),
    "ignored-bin/lib.dylib": (_macho(6), 0o755, False),
    "ignored-bin/obj.o": (_macho(1), 0o644, False),
    "ignored-bin/libgd.so": (_elf(3), 0o755, False),
    "ignored-bin/universal.dylib": (_fat(_macho(6)), 0o755, False),
    "ignored-bin/Foo.class": (b"\xca\xfe\xba\xbe\x00\x00\x00\x34" + b"\0" * 56, 0o755, False),
    "ignored-bin/Bar.class": (b"\xca\xfe\xba\xbe\x00\x00\x00\x34" + b"\0" * 56, 0o644, False),
    "ignored-bin/run.sh": (b"#!/bin/sh\necho hi\n", 0o755, False),
    "ignored-bin/config.json": (b"{}\n", 0o644, False),
    ".env": (b"KEY=1\n", 0o600, False),
    "node_modules/esbuild/bin/esbuild": (_elf(2), 0o755, False),
    "target/debug/app": (_MACHO, 0o755, False),
    "vendor/tool": (_MACHO, 0o755, False),
}


def _repo_with_binaries(repo: Path) -> None:
    (repo / "runner").mkdir()
    (repo / "runner" / "main.go").write_text("package main\n")
    (repo / "tracked-tool").write_bytes(_MACHO)
    (repo / ".gitignore").write_text(
        "node_modules/\ntarget/\nvendor/\nignored-bin/\nPods/\n.docker-data/\njoy-companion\nrunner/joy-runner\n"
        "server\npie\nuniversal\n.env\nlink-bin\n"
    )
    subprocess.run(["git", "add", "-f", ".gitignore", "runner/main.go", "tracked-tool"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "tracked"], cwd=repo, check=True)
    for rel, (data, mode, _) in _BINARIES.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_bytes(data)
        (repo / rel).chmod(mode)
    (repo / ".docker-data" / "pg").mkdir(parents=True)
    (repo / ".docker-data" / "pg" / "base.dat").write_bytes(b"rows")


def _assert_binaries_stripped(wt_path: Path) -> None:
    left = {rel for rel, (_, _, strip) in _BINARIES.items() if strip and (wt_path / rel).exists()}
    assert left == set()
    for rel, (data, _, strip) in _BINARIES.items():
        if not strip:
            assert (wt_path / rel).read_bytes() == data, rel
    assert not (wt_path / ".docker-data").exists()
    assert (wt_path / "tracked-tool").read_bytes() == _MACHO
    assert (wt_path / "runner" / "main.go").is_file()


def test_strip_removes_ignored_native_binaries_and_docker_data_only(tmp_repo: Path):
    from lib.git_ops import _strip_copied_secrets
    _repo_with_binaries(tmp_repo)
    (tmp_repo / "link-bin").symlink_to("tracked-tool")
    _strip_copied_secrets(tmp_repo)
    _assert_binaries_stripped(tmp_repo)
    assert (tmp_repo / "link-bin").is_symlink()


def test_seed_never_leaves_root_or_subpath_binaries_in_new_worktree(tmp_repo: Path, tmp_path: Path, monkeypatch):
    _repo_with_binaries(tmp_repo)
    _stub_wt(tmp_path, monkeypatch)
    wt_path = tmp_repo.parent / "wt-bin"
    add_worktree_new_branch(tmp_repo, wt_path, "feat/bin", "main")
    _assert_binaries_stripped(wt_path)
    assert (tmp_repo / "joy-companion").read_bytes() == _MACHO


def test_wt_default_excludes_cover_docker_data():
    from lib.git_ops import _WT_DEFAULT_EXCLUDES
    assert '".docker-data/"' in _WT_DEFAULT_EXCLUDES


@pytest.mark.parametrize("name, data, mode, expected", [
    ("app", _MACHO, 0o755, True),
    ("app-be", _macho(2, b"\xfe\xed\xfa\xcf", "big"), 0o644, True),
    ("go-bin", _elf(2), 0o644, True),
    ("pie", _elf(3), 0o755, True),
    ("fat", _fat(_MACHO), 0o755, True),
    ("fat-noexec", _fat(_MACHO), 0o644, False),
    ("lib.dylib", _macho(6), 0o755, False),
    ("obj.o", _macho(1), 0o644, False),
    ("libgd.so", _elf(3), 0o755, False),
    ("pie-noexec", _elf(3), 0o644, False),
    ("fat.dylib", _fat(_macho(6)), 0o755, False),
    ("Foo.class", b"\xca\xfe\xba\xbe\x00\x00\x00\x34" + b"\0" * 56, 0o755, False),
    ("run.sh", b"#!/bin/sh\n", 0o755, False),
    ("short", b"\x7fEL", 0o755, False),
])
def test_is_native_binary_only_matches_executables(tmp_path: Path, name, data, mode, expected):
    from lib.git_ops import _is_native_binary
    p = tmp_path / name
    p.write_bytes(data)
    p.chmod(mode)
    assert _is_native_binary(p) is expected
    link = tmp_path / f"{name}-link"
    link.symlink_to(p)
    assert _is_native_binary(link) is False


def test_wt_default_excludes_cover_third_party():
    from lib.git_ops import _WT_DEFAULT_EXCLUDES
    assert '"third_party/"' in _WT_DEFAULT_EXCLUDES


def test_strip_removes_ignored_third_party_trees_and_keeps_tracked_files(tmp_repo: Path, tmp_path: Path):
    """AC-1: a copied gitignored third_party/ (root, under a tracked third_party/, or nested in a
    collapsed ignored parent) goes, symlinks included, without following them or touching tracked files."""
    from lib.git_ops import _strip_copied_secrets
    ext = tmp_path / "ext-glasses"
    ext.mkdir()
    (ext / "Main.kt").write_text("fun main() {}\n")
    (tmp_repo / ".gitignore").write_text("/third_party/rokid/\npackages/\n")
    (tmp_repo / "third_party").mkdir()
    (tmp_repo / "third_party" / "LICENSE").write_text("tracked\n")
    subprocess.run(["git", "add", "-f", ".gitignore", "third_party/LICENSE"], cwd=tmp_repo, check=True)
    subprocess.run(["git", "commit", "-qm", "tracked third_party"], cwd=tmp_repo, check=True)
    rokid = tmp_repo / "third_party" / "rokid"
    (rokid / "build" / "glasses").mkdir(parents=True)
    (rokid / "build" / "glasses" / "App.kt").write_text("class App\n")
    (rokid / "glasses").symlink_to(ext)
    nested = tmp_repo / "packages" / "sdk" / "third_party"
    nested.mkdir(parents=True)
    (nested / "lib.c").write_text("int x;\n")
    (tmp_repo / "packages" / "sdk" / "keep.txt").write_text("keep\n")

    _strip_copied_secrets(tmp_repo)

    assert not rokid.exists() and not rokid.is_symlink()
    assert not nested.exists()
    assert (tmp_repo / "packages" / "sdk" / "keep.txt").is_file()
    assert (tmp_repo / "third_party" / "LICENSE").read_text() == "tracked\n"
    assert (ext / "Main.kt").is_file(), "the symlink target outside the worktree must survive"


def test_is_native_binary_fd_reads_through_the_given_fd(tmp_path: Path):
    """The fd, not the path, decides: renaming a script over the path after open changes nothing."""
    from lib.git_ops import _is_native_binary_fd
    p = tmp_path / "app"
    p.write_bytes(_MACHO)
    p.chmod(0o755)
    fd = os.open(p, os.O_RDONLY)
    try:
        os.read(fd, 3)
        (tmp_path / "evil").write_bytes(b"#!/bin/sh\n")
        os.replace(tmp_path / "evil", p)
        assert _is_native_binary_fd(fd, "app") is True
        assert _is_native_binary_fd(fd, "libapp.so") is True
    finally:
        os.close(fd)
