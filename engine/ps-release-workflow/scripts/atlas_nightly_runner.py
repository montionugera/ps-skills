#!/usr/bin/env python3
"""Nightly full gates (precheck + integration) on the _release head of each Atlas repo.

    python3 atlas_nightly_runner.py [--dry-run] [--repos-root DIR]

Each repo gets one `gate="nightly"` line in gate-times.jsonl. A failure on code that had
passed a scoped Gate 1 is recorded as a `nightly-selector-hole` incident.
"""
import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parent.parent))

import argparse
import os
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

from lib import gate_times
from lib.gate_lock import gate_slot, refuse_inside_slot
from lib.hooks import resolve_hook
from lib.release_integrity import is_bookkeeping_path
from lib.sccache_env import apply_sccache_env
from lib.state import file_lock

REPOS = ("atlas-world-svc", "atlas-character-forge", "atlas-map-forge")
DEFAULT_REPOS_ROOT = Path.home() / "workspace/repos"
DEFAULT_DB = Path.home() / "OpenBot/Shared/Data/agent-data.db"
LOCK_WAIT_SECS = 3600.0


def release_tree(repo: Path) -> Path:
    return repo / ".claude/worktrees/_release"


def _git(tree: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=tree, capture_output=True, text=True, timeout=60)


def scoped_gate1_passed(repo_name: str, tree: Path, head: str) -> bool:
    """True when a scoped Gate 1 passed on a commit that differs from head only by psrw bookkeeping."""
    shas = {r["sha"] for r in gate_times.last_runs(10**9)
            if (r.get("repo"), r.get("gate"), r.get("result"), r.get("tier")) ==
            (repo_name, "gate1", "pass", "scoped") and r.get("sha")}
    for sha in shas:
        if sha == head:
            return True
        diff = _git(tree, "diff", "--name-only", "-z", "--end-of-options", sha, head)
        if diff.returncode == 0 and all(is_bookkeeping_path(p) for p in diff.stdout.split("\0") if p):
            return True
    return False


def insert_incident(db: Path, repo_name: str, head: str, log: Path) -> None:
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    conn = sqlite3.connect(f"{Path(db).resolve().as_uri()}?mode=rw", uri=True, timeout=30)
    try:
        with conn:
            conn.execute(
                "INSERT INTO incidents (alert_key, source, service, severity, title, summary, owner_agent,"
                " status, recurrence_count, created_at, updated_at)"
                " VALUES (?, 'nightly-selector-hole', ?, 'warning', ?, ?, 'Patty', 'open', 1, ?, ?)"
                " ON CONFLICT(alert_key) DO UPDATE SET recurrence_count = recurrence_count + 1,"
                " status = 'open', updated_at = excluded.updated_at",
                (f"nightly-selector-hole:{repo_name}:{head[:12]}", repo_name,
                 f"Nightly full gates failed on a scoped-pass commit in {repo_name}",
                 f"Scoped Gate 1 passed, nightly full run failed at {head}. Log: {log}", now, now))
    finally:
        conn.close()


def _clean_head(tree: Path) -> str | None:
    """HEAD when the worktree matches it exactly, else None."""
    status = _git(tree, "status", "--porcelain", "--untracked-files=normal")
    if status.returncode != 0 or status.stdout.strip():
        return None
    return gate_times.head_sha(tree)


def run_repo(repo: Path, db: Path) -> bool:
    """Run one repo's nightly gates; False on a failed or impossible run."""
    tree = release_tree(repo)
    if not tree.is_dir():
        print(f"[nightly] {repo.name}: no _release worktree, nothing to check")
        gate_times._append("nightly", repo, "nightly", datetime.now(timezone.utc), 0.0, "no_release")
        return True
    recorded = False
    head, stable = None, False
    log = None
    try:
        def run() -> int:
            nonlocal stable
            if head is None:
                print(f"[nightly] {repo.name}: _release is dirty or unreadable, gates not run", file=sys.stderr)
                return 1
            env = apply_sccache_env(dict(os.environ))
            rc = gate_times.run_teed([str(precheck), "--no-install"], cwd=tree,
                                     env={**env, "PRECHECK_FULL": "1"}, log=log)
            rc = rc or gate_times.run_teed([str(integ)], cwd=tree, env=env, log=log)
            stable = _clean_head(tree) == head
            if not stable:
                print(f"[nightly] {repo.name}: _release moved or became dirty during the run", file=sys.stderr)
                return rc or 1
            return rc

        # Same order as ship and promote: the _release lock first, then the gate slot.
        # Nothing is read from _release before its lock is held, and hooks only from a clean HEAD:
        # the hooks that run are then the ones committed at the SHA the row records.
        with file_lock(tree, timeout=LOCK_WAIT_SECS):
            head = _clean_head(tree)
            precheck = integ = None
            if head is not None:
                precheck, integ = resolve_hook(tree, "precheck"), resolve_hook(tree, "integration")
            log = gate_times.gate_log_path(tree, "nightly")
            with gate_slot(f"nightly {repo.name}",
                           meta={"repo": repo.name, "feature": "nightly", "gate": "nightly",
                                 "cmd": precheck.name if precheck else "precheck"}):
                recorded = True  # from here timed() writes the row, also when run() raises
                rc = gate_times.timed("nightly", tree, run, feature="nightly", log_path=log,
                                      extra={"sha": head, "tier": "full"}, fail_on_skip=True)
    except Exception as e:
        if not recorded:
            gate_times._append("nightly", repo, "nightly", datetime.now(timezone.utc), 0.0, "error",
                               {"error": f"{type(e).__name__}: {e}"[:300]})
        raise
    if rc == 0:
        return True
    if stable and scoped_gate1_passed(repo.name, tree, head):
        insert_incident(db, repo.name, head, log)
        print(f"[nightly] {repo.name}: nightly-selector-hole incident recorded")
    return False


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--dry-run", action="store_true", help="print what would run; run and write nothing")
    p.add_argument("--repos-root", type=Path, default=DEFAULT_REPOS_ROOT)
    args = p.parse_args(argv)
    if not args.dry_run and refuse_inside_slot("atlas-nightly"):
        return 1
    db = Path(os.environ.get("PSRW_INCIDENTS_DB") or DEFAULT_DB)
    ok = True
    for name in REPOS:
        repo = args.repos_root / name
        if args.dry_run:
            tree = release_tree(repo)
            state = f"would run full precheck + integration in {tree}" if tree.is_dir() else "no _release worktree"
            print(f"[nightly] {name}: {state}")
            continue
        try:
            ok = run_repo(repo, db) and ok
        except Exception as e:  # one broken repo must not stop the others
            print(f"[nightly] {name}: {type(e).__name__}: {e}", file=sys.stderr)
            ok = False
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
