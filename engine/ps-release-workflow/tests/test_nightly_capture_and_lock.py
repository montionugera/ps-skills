"""#593 regression tests for H2 (capture failure across both nightly commands) and H3 (hook resolved before the lock).

Written to FAIL on 4c345a6 and PASS on the fix. Uses the helpers of tests/test_gate_times.py.
"""
import contextlib
import errno
import json
import os
import subprocess

import pytest

from lib import gate_times
from lib.hooks import HookPathError
from tests.test_gate_times import _lines, _nightly_outcome, _nightly_repo, _script

SKIP = "echo '[gate-skip] browser no-env'"
EIO = OSError(errno.EIO, "Input/output error")


def _fail_log_open(monkeypatch, nth: int) -> list:
    """os.open of the gate log raises EIO on the nth run_teed call (1-based); other opens are real."""
    real, seen = os.open, []

    def fake(path, flags, *a, **k):
        if str(path).endswith(".log") and "gate-logs" in str(path):
            seen.append(path)
            if len(seen) == nth:
                raise EIO
        return real(path, flags, *a, **k)

    monkeypatch.setattr(gate_times.os, "open", fake)
    return seen


def _fail_log_write(monkeypatch, nth: int) -> None:
    """The nth log sink accepts the open and then fails every write with EIO."""
    real, count = os.fdopen, [0]

    class Broken:
        closed = False

        def __init__(self, fh):
            self._fh = fh

        def write(self, _view):
            raise EIO

        def close(self):
            self.closed = True
            self._fh.close()

    def fake(fd, mode="r", *a, **k):
        fh = real(fd, mode, *a, **k)
        if mode == "ab":
            count[0] += 1
            if count[0] == nth:
                return Broken(fh)
        return fh

    monkeypatch.setattr(gate_times.os, "fdopen", fake)


# ---- H2 -------------------------------------------------------------------------------------

@pytest.mark.parametrize("nth,precheck,integ", [
    (2, "exit 0", SKIP),   # Audy's case: integration output never reaches the log
    (1, SKIP, "exit 0"),   # precheck output never reaches the log
    (1, "exit 0", SKIP),   # one command unlogged, the other one skipped
    (2, SKIP, "exit 0"),
    (1, "exit 0", "exit 0"),  # no skip printed at all: still not provably skip-free
    (2, "exit 0", "exit 0"),
])
def test_nightly_never_passes_when_a_log_open_fails(_isolate_home, tmp_path, monkeypatch, nth, precheck, integ):
    from scripts import atlas_nightly_runner as nightly
    repo, _, db = _nightly_repo(tmp_path, monkeypatch, precheck=precheck, integ=integ)
    seen = _fail_log_open(monkeypatch, nth)
    assert nightly.run_repo(repo, db) is False
    row, _ = _nightly_outcome(_isolate_home, db)
    assert (row["result"], row["skips"]) == ("fail", None)
    assert len(seen) == 2  # both commands ran and both tried to log


@pytest.mark.parametrize("nth,precheck,integ", [(1, SKIP, "echo ok"), (2, "echo ok", SKIP), (1, "echo ok", "echo ok")])
def test_nightly_never_passes_when_a_log_write_fails(_isolate_home, tmp_path, monkeypatch, nth, precheck, integ):
    from scripts import atlas_nightly_runner as nightly
    repo, _, db = _nightly_repo(tmp_path, monkeypatch, precheck=precheck, integ=integ)
    _fail_log_write(monkeypatch, nth)
    assert nightly.run_repo(repo, db) is False
    row, _ = _nightly_outcome(_isolate_home, db)
    assert (row["result"], row["skips"]) == ("fail", None)


def test_nightly_never_passes_when_the_log_is_replaced_between_commands(_isolate_home, tmp_path, monkeypatch):
    """The counted bytes must be the bytes run_teed wrote: a log that lost the first command is not evidence."""
    from scripts import atlas_nightly_runner as nightly
    repo, _, db = _nightly_repo(tmp_path, monkeypatch, integ="echo ok",
                                precheck=SKIP + '; rm -f "$HOME"/.cache/psrw/gate-logs/*.log')
    assert nightly.run_repo(repo, db) is False
    row, _ = _nightly_outcome(_isolate_home, db)
    assert (row["result"], row["skips"]) == ("fail", None)


def test_nightly_clean_run_still_passes_with_one_log_holding_both_commands(_isolate_home, tmp_path, monkeypatch):
    from scripts import atlas_nightly_runner as nightly
    repo, _, db = _nightly_repo(tmp_path, monkeypatch, precheck="echo from-precheck", integ="echo from-integration >&2")
    assert nightly.run_repo(repo, db) is True
    row, rows = _nightly_outcome(_isolate_home, db)
    assert (row["result"], row["skips"], rows) == ("pass", 0, [])
    (log,) = (_isolate_home / ".cache/psrw/gate-logs").glob("atlas-map-forge-nightly-*.log")
    assert "from-precheck" in log.read_text() and "from-integration" in log.read_text()


def test_gate1_still_passes_when_its_log_cannot_be_opened(_isolate_home, tmp_path, monkeypatch):
    """Recording never fails a gate that does not ask for fail_on_skip; it only loses the count."""
    sh = _script(tmp_path / "precheck.sh", SKIP)
    log = gate_times.gate_log_path(tmp_path, "gate1")
    _fail_log_open(monkeypatch, 1)
    run = lambda: gate_times.run_teed([str(sh)], cwd=tmp_path, env=dict(os.environ), log=log)
    assert gate_times.timed("gate1", tmp_path, run, log_path=log) == 0
    assert _lines(_isolate_home)[-1]["skips"] is None


def test_a_log_nobody_teed_into_is_not_skip_free(_isolate_home, tmp_path):
    log = tmp_path / "written-by-someone-else.log"
    log.write_text("all good\n")
    assert gate_times.timed("gate2", tmp_path, lambda: 0, log_path=log, fail_on_skip=True) == 1
    assert _lines(_isolate_home)[-1]["skips"] is None


# ---- H3 -------------------------------------------------------------------------------------

def _commit(tree, msg):
    git = lambda *a: subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *a], cwd=tree,
                                    check=True, capture_output=True, text=True).stdout.strip()
    git("add", "-A")
    git("commit", "-qm", msg)
    return git("rev-parse", "HEAD")


def _a_ship_lands_while_the_runner_waits(monkeypatch, nightly, land):
    """file_lock that first lets a concurrent ship (holding the lock) commit, then hands over the lock."""
    real, landed = nightly.file_lock, []

    @contextlib.contextmanager
    def lock(target, *a, **k):
        landed.append(land())
        with real(target, *a, **k):
            yield

    monkeypatch.setattr(nightly, "file_lock", lock)
    return landed


@pytest.mark.parametrize("hook", ["integration", "precheck"])
def test_nightly_runs_the_hook_of_the_head_it_records(_isolate_home, tmp_path, monkeypatch, hook):
    from scripts import atlas_nightly_runner as nightly
    repo, tree, db = _nightly_repo(tmp_path, monkeypatch)  # legacy hooks exit 0

    def land():
        _script(tree / "scripts" / f"{hook}-v2.sh", "exit 7")
        (tree / ".release.json").write_text(json.dumps({"hooks": {hook: f"scripts/{hook}-v2.sh"}}))
        return _commit(tree, f"switch {hook} hook")

    landed = _a_ship_lands_while_the_runner_waits(monkeypatch, nightly, land)
    assert nightly.run_repo(repo, db) is False
    row, _ = _nightly_outcome(_isolate_home, db)
    assert (row["result"], row["sha"]) == ("fail", landed[0])


def test_nightly_refuses_an_invalid_hook_committed_while_it_waited(_isolate_home, tmp_path, monkeypatch):
    from scripts import atlas_nightly_runner as nightly
    repo, tree, db = _nightly_repo(tmp_path, monkeypatch)

    def land():
        (tree / ".release.json").write_text(json.dumps({"hooks": {"integration": "/usr/bin/true"}}))
        return _commit(tree, "bad hook")

    _a_ship_lands_while_the_runner_waits(monkeypatch, nightly, land)
    with pytest.raises(HookPathError):
        nightly.run_repo(repo, db)
    rows = [r for r in _lines(_isolate_home) if r["gate"] == "nightly"]
    assert [r["result"] for r in rows] == ["error"]


def test_nightly_reads_nothing_from_release_before_it_holds_the_lock(_isolate_home, tmp_path, monkeypatch):
    from scripts import atlas_nightly_runner as nightly
    repo, tree, db = _nightly_repo(tmp_path, monkeypatch)
    held, calls = [], []

    @contextlib.contextmanager
    def lock(target, *a, **k):
        with real_lock(target, *a, **k):
            held.append(True)
            try:
                yield
            finally:
                held.pop()

    def spy(name, real):
        def wrapped(*a, **k):
            calls.append((name, bool(held)))
            return real(*a, **k)
        return wrapped

    real_lock = nightly.file_lock
    monkeypatch.setattr(nightly, "file_lock", lock)
    monkeypatch.setattr(nightly, "resolve_hook", spy("resolve_hook", nightly.resolve_hook))
    monkeypatch.setattr(nightly, "_clean_head", spy("_clean_head", nightly._clean_head))
    assert nightly.run_repo(repo, db) is True
    assert calls and all(locked for _, locked in calls)
    names = [n for n, _ in calls]
    assert names.index("_clean_head") < names.index("resolve_hook")  # hooks only from a HEAD known clean


def test_nightly_does_not_resolve_hooks_of_a_dirty_release(_isolate_home, tmp_path, monkeypatch):
    from scripts import atlas_nightly_runner as nightly
    repo, tree, db = _nightly_repo(tmp_path, monkeypatch, precheck="touch ran")
    (tree / ".release.json").write_text(json.dumps({"hooks": {"precheck": "/usr/bin/true"}}))  # uncommitted
    assert nightly.run_repo(repo, db) is False
    row, rows = _nightly_outcome(_isolate_home, db)
    assert (row["result"], rows, (tree / "ran").exists()) == ("fail", [], False)
