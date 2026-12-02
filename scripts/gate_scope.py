#!/usr/bin/env python3
"""Fail-closed change-scope classifier for Gate 1 (precheck) and Gate 2 (integration/CI).

Stdlib-only. Computes changed files relative to a base ref (default `origin/main`,
or `PSRW_GATE_BASE` when set) plus staged, unstaged, and untracked files.

Fail-closed invariants:
  - `GATE_FULL=1` or `PRECHECK_FULL=1` -> all scopes active, docs_only=False.
  - Any git command failure -> all scopes active, docs_only=False.
  - No changed files detected -> all scopes active, docs_only=False.
  - Any changed file outside known fast-path / scoped areas -> all scopes active.
"""
from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

DOCS_CONFIG_EXACT = {".gitignore", ".claude/team-org.json", ".release.json"}
BOOKKEEPING_PREFIXES = (".claude/idea_backlog/", ".claude/refined_backlog/", ".claude/epic_backlog/")
TESTED_DOC_PREFIXES = ("skills/", "engine/")
TESTED_DOC_EXACT = {"README.md"}
PYTHON_PREFIXES = ("engine/", "skills/", "bin/", "tests/", "scripts/", ".github/")
VAULT_PREFIX = "tools/vault-engine/"
REACT_PREFIX = "skills/ps-commu-explain/assets/template-react/"
TRUTHY = {"1", "true", "yes"}


def _is_truthy(val: str | None) -> bool:
    return (val or "").strip().lower() in TRUTHY


def _norm(path: str) -> str:
    p = path.replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p.lstrip("/")


def is_docs_config_file(path: str) -> bool:
    p = _norm(path)
    if p in TESTED_DOC_EXACT or any(p.startswith(prefix) for prefix in TESTED_DOC_PREFIXES):
        return False
    if p in DOCS_CONFIG_EXACT or p.endswith("/.gitignore"):
        return True
    if any(p.startswith(prefix) for prefix in BOOKKEEPING_PREFIXES):
        return True
    if p.endswith(".md"):
        return True
    if p.startswith("docs/"):
        return True
    return False


def is_vault_engine_file(path: str) -> bool:
    p = _norm(path)
    if p.startswith(VAULT_PREFIX):
        return True
    name = p.rsplit("/", 1)[-1]
    return name in ("go.mod", "go.sum")


def is_python_suite_file(path: str) -> bool:
    p = _norm(path)
    return p in TESTED_DOC_EXACT or any(p.startswith(prefix) for prefix in PYTHON_PREFIXES)


def is_react_template_file(path: str) -> bool:
    p = _norm(path)
    return p.startswith(REACT_PREFIX)


def _git_lines(repo_root: Path, *args: str) -> list[str] | None:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return None
    if proc.returncode != 0:
        return None
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def collect_changed_files(repo_root: Path, base_ref: str) -> tuple[list[str] | None, str | None]:
    """Return (sorted changed paths, None) or (None, error_reason) on git failure."""
    committed = _git_lines(repo_root, "diff", "--name-only", f"{base_ref}...HEAD")
    if committed is None:
        return None, f"git diff {base_ref}...HEAD failed"
    staged = _git_lines(repo_root, "diff", "--name-only", "--cached")
    if staged is None:
        return None, "git diff --cached failed"
    unstaged = _git_lines(repo_root, "diff", "--name-only")
    if unstaged is None:
        return None, "git diff failed"
    untracked = _git_lines(repo_root, "ls-files", "--others", "--exclude-standard")
    if untracked is None:
        return None, "git ls-files --others failed"
    merged = sorted({_norm(p) for p in (*committed, *staged, *unstaged, *untracked) if p})
    return merged, None


def classify_files(
    changed_files: list[str] | None,
    *,
    force_full: bool = False,
    error_reason: str | None = None,
) -> dict:
    if force_full:
        return {
            "full_mode": True,
            "docs_only": False,
            "run_vault_engine": True,
            "run_python": True,
            "run_react": True,
            "changed_files": changed_files or [],
            "reason": "GATE_FULL/PRECHECK_FULL set",
        }
    if changed_files is None:
        return {
            "full_mode": True,
            "docs_only": False,
            "run_vault_engine": True,
            "run_python": True,
            "run_react": True,
            "changed_files": [],
            "reason": f"fail-closed: {error_reason or 'git diff unavailable'}",
        }
    if not changed_files:
        return {
            "full_mode": True,
            "docs_only": False,
            "run_vault_engine": True,
            "run_python": True,
            "run_react": True,
            "changed_files": [],
            "reason": "fail-closed: no changed files detected",
        }
    if all(is_docs_config_file(p) for p in changed_files):
        return {
            "full_mode": False,
            "docs_only": True,
            "run_vault_engine": False,
            "run_python": False,
            "run_react": False,
            "changed_files": changed_files,
            "reason": f"docs/config-only ({len(changed_files)} file(s))",
        }

    run_vault = False
    run_python = False
    run_react = False
    unclassified: list[str] = []

    for p in changed_files:
        if is_docs_config_file(p):
            continue
        matched = False
        if is_vault_engine_file(p):
            run_vault = True
            matched = True
        if is_react_template_file(p):
            run_react = True
            matched = True
        if is_python_suite_file(p):
            run_python = True
            matched = True
        if not matched:
            unclassified.append(p)

    if unclassified:
        return {
            "full_mode": True,
            "docs_only": False,
            "run_vault_engine": True,
            "run_python": True,
            "run_react": True,
            "changed_files": changed_files,
            "reason": f"fail-closed: unclassified path(s): {', '.join(unclassified[:5])}",
        }

    scopes = [
        name
        for name, active in (
            ("vault_engine", run_vault),
            ("python", run_python),
            ("react", run_react),
        )
        if active
    ]
    return {
        "full_mode": False,
        "docs_only": False,
        "run_vault_engine": run_vault,
        "run_python": run_python,
        "run_react": run_react,
        "changed_files": changed_files,
        "reason": f"selective ({', '.join(scopes)})",
    }


def compute_scope(repo_root: Path, base_ref: str | None = None, env: dict[str, str] | None = None) -> dict:
    env_map = os.environ if env is None else env
    if _is_truthy(env_map.get("GATE_FULL")) or _is_truthy(env_map.get("PRECHECK_FULL")):
        return classify_files(None, force_full=True)
    effective_base = base_ref or env_map.get("PSRW_GATE_BASE") or "origin/main"
    files, err = collect_changed_files(repo_root, effective_base)
    return classify_files(files, error_reason=err)


def run_docs_fast_path(repo_root: Path, changed_files: list[str]) -> int:
    json_targets: list[Path] = []
    for rel in changed_files:
        if rel.endswith(".json"):
            p = repo_root / rel
            if p.is_file():
                json_targets.append(p)
    team_org = repo_root / ".claude" / "team-org.json"
    if team_org.is_file() and team_org not in json_targets:
        json_targets.append(team_org)

    for jp in json_targets:
        try:
            json.loads(jp.read_text(encoding="utf-8"))
        except Exception as exc:
            print(f"❌ JSON syntax error in {jp}: {exc}", file=sys.stderr)
            return 1

    validator = repo_root / "skills" / "wave-team" / "scripts" / "validate_org.py"
    if team_org.is_file() and validator.is_file():
        proc = subprocess.run(
            [sys.executable, str(validator), "validate", "--repo-root", str(repo_root), str(team_org)],
            cwd=repo_root,
            check=False,
        )
        if proc.returncode != 0:
            return proc.returncode

    print(f"⚡ Docs/config-only fast path passed ({len(changed_files)} file(s))")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Classify changed files for fail-closed gate scoping.")
    parser.add_argument("--repo-root", default=".", help="Repository root directory")
    parser.add_argument("--base", default=None, help="Base git ref (default: $PSRW_GATE_BASE or origin/main)")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--json", action="store_true", help="Emit JSON classification")
    group.add_argument("--shell", action="store_true", help="Emit shell variable assignments")
    group.add_argument(
        "--check",
        choices=("full_mode", "docs_only", "vault_engine", "python", "react"),
        help="Exit 0 if the named scope is active, 1 otherwise",
    )
    group.add_argument(
        "--run-docs-fast-path",
        action="store_true",
        help="Run JSON syntax + validate_org.py checks for docs/config-only changes",
    )
    args = parser.parse_args(argv)
    repo_root = Path(args.repo_root).resolve()
    scope = compute_scope(repo_root, base_ref=args.base)

    if args.run_docs_fast_path:
        return run_docs_fast_path(repo_root, scope["changed_files"])
    if args.shell:
        print(f"GATE_FULL_MODE={1 if scope['full_mode'] else 0}")
        print(f"GATE_DOCS_ONLY={1 if scope['docs_only'] else 0}")
        print(f"GATE_RUN_VAULT_ENGINE={1 if scope['run_vault_engine'] else 0}")
        print(f"GATE_RUN_PYTHON={1 if scope['run_python'] else 0}")
        print(f"GATE_RUN_REACT={1 if scope['run_react'] else 0}")
        print(f"GATE_REASON={shlex.quote(scope['reason'])}")
        return 0
    if args.check:
        key_map = {
            "full_mode": "full_mode",
            "docs_only": "docs_only",
            "vault_engine": "run_vault_engine",
            "python": "run_python",
            "react": "run_react",
        }
        return 0 if scope[key_map[args.check]] else 1

    print(json.dumps(scope, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
