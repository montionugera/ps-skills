"""Joymify pnpm-only Gate 1 guard for ps-release-workflow.

Blocks newly added/modified package-lock.json or yarn.lock files, and newly added
npm ci / npm install (non-global) / yarn install commands in scripts/precheck.sh,
.github/workflows/*.yml, or Dockerfile* unless .pnpm-exempt exists at repo root.
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

FORBIDDEN_LOCKFILES = frozenset({"package-lock.json", "yarn.lock"})
CMD_WATCH_RE = re.compile(
    r"(?:^|/)(?:scripts/precheck\.sh|\.github/workflows/[^/]+\.ya?ml|Dockerfile(?:\.[^/]+)?)$"
)
FORBIDDEN_CMD_RE = re.compile(
    r"\b(?:npm\s+ci|npm\s+install(?!\s+-g\b)|yarn\s+install)\b"
)


def _is_watched_file(rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    if "/node_modules/" in f"/{norm}/" or norm.startswith(".git/"):
        return False
    return bool(CMD_WATCH_RE.search(norm))


def _scan_added_lines(rel_path: str, lines: list[str]) -> list[str]:
    hits: list[str] = []
    for raw in lines:
        s = raw.strip()
        if not s or s.startswith("#"):
            continue
        if FORBIDDEN_CMD_RE.search(s):
            hits.append(f"forbidden_pkg_cmd:{rel_path}:{s[:80]}")
    return hits


def check_pnpm_policy(tree: Path, *, base_ref: str | None = None) -> list[str]:
    """Return list of pnpm-policy violations in tree (empty list = pass)."""
    resolved = tree.expanduser().resolve()
    if not resolved.is_dir() or (resolved / ".pnpm-exempt").exists():
        return []

    top = subprocess.run(
        ["git", "-C", str(resolved), "rev-parse", "--show-toplevel"],
        capture_output=True, text=True, timeout=5, check=False,
    )
    if top.returncode != 0 or not top.stdout.strip():
        if (resolved / ".git").exists():
            return [f"pnpm_guard_git_error:rev_parse_toplevel:exit={top.returncode}"]
        return []
    root = Path(top.stdout.strip())
    if (root / ".pnpm-exempt").exists():
        return []

    violations: list[str] = []
    seen: set[str] = set()

    def add(v: str) -> None:
        if v not in seen:
            seen.add(v)
            violations.append(v)

    # 1. Untracked non-ignored files
    untracked = subprocess.run(
        ["git", "-C", str(root), "ls-files", "--others", "--exclude-standard"],
        capture_output=True, text=True, timeout=5, check=False,
    )
    if untracked.returncode != 0:
        add(f"pnpm_guard_git_error:ls_files:exit={untracked.returncode}")
    else:
        for rel in (ln.strip() for ln in untracked.stdout.splitlines() if ln.strip()):
            if "/node_modules/" in f"/{rel}/":
                continue
            if Path(rel).name in FORBIDDEN_LOCKFILES:
                add(f"forbidden_lockfile:{rel}")
            elif _is_watched_file(rel):
                fp = root / rel
                if fp.is_file():
                    try:
                        for v in _scan_added_lines(rel, fp.read_text(encoding="utf-8", errors="ignore").splitlines()):
                            add(v)
                    except OSError:
                        pass

    # 2. Working tree vs HEAD + feature branch vs base_ref (or origin/main|main)
    diff_specs: list[list[str]] = []
    head_probe = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "--verify", "--quiet", "HEAD"],
        capture_output=True, text=True, timeout=5, check=False,
    )
    if head_probe.returncode == 0:
        diff_specs.append(["HEAD"])
        target = base_ref
        if not target:
            for cand in ("origin/main", "main", "origin/master", "master"):
                cand_probe = subprocess.run(
                    ["git", "-C", str(root), "rev-parse", "--verify", "--quiet", cand],
                    capture_output=True, text=True, timeout=5, check=False,
                )
                if cand_probe.returncode == 0:
                    target = cand
                    break
                if cand_probe.returncode != 1:
                    add(f"pnpm_guard_git_error:rev_parse_base_probe:exit={cand_probe.returncode}")
                    break
        if target:
            mb = subprocess.run(
                ["git", "-C", str(root), "merge-base", target, "HEAD"],
                capture_output=True, text=True, timeout=5, check=False,
            )
            head_sha = subprocess.run(
                ["git", "-C", str(root), "rev-parse", "HEAD"],
                capture_output=True, text=True, timeout=5, check=False,
            )
            if mb.returncode != 0:
                add(f"pnpm_guard_git_error:merge_base:exit={mb.returncode}")
            elif head_sha.returncode != 0:
                add(f"pnpm_guard_git_error:rev_parse_head:exit={head_sha.returncode}")
            elif mb.stdout.strip() != head_sha.stdout.strip():
                diff_specs.append([f"{mb.stdout.strip()}..HEAD"])
    elif head_probe.returncode == 1:
        diff_specs.append(["--cached"])
    else:
        add(f"pnpm_guard_git_error:rev_parse_head_probe:exit={head_probe.returncode}")

    for spec in diff_specs:
        ns = subprocess.run(
            ["git", "-C", str(root), "-c", "diff.noprefix=false", "diff", "--no-ext-diff", "--name-status", "--diff-filter=AM", *spec],
            capture_output=True, text=True, timeout=5, check=False,
        )
        if ns.returncode != 0:
            add(f"pnpm_guard_git_error:diff_name_status:exit={ns.returncode}")
            continue
        watched: list[str] = []
        for ln in ns.stdout.splitlines():
            parts = ln.split("\t", 1)
            if len(parts) != 2:
                continue
            rel = parts[1].strip()
            if "/node_modules/" in f"/{rel}/":
                continue
            if Path(rel).name in FORBIDDEN_LOCKFILES:
                add(f"forbidden_lockfile:{rel}")
            elif _is_watched_file(rel):
                watched.append(rel)
        if watched:
            df = subprocess.run(
                ["git", "-C", str(root), "-c", "diff.noprefix=false", "diff", "--no-ext-diff", "--src-prefix=a/", "--dst-prefix=b/", "-U0", "--no-color", *spec, "--", *watched],
                capture_output=True, text=True, timeout=5, check=False,
            )
            if df.returncode != 0:
                add(f"pnpm_guard_git_error:diff_patch:exit={df.returncode}")
            else:
                cur_file = ""
                added: list[str] = []
                for dln in df.stdout.splitlines():
                    if dln.startswith("+++ b/"):
                        if cur_file and added:
                            for v in _scan_added_lines(cur_file, added):
                                add(v)
                        cur_file = dln[len("+++ b/"):].strip()
                        added = []
                    elif dln.startswith("+") and not dln.startswith("+++"):
                        added.append(dln[1:])
                if cur_file and added:
                    for v in _scan_added_lines(cur_file, added):
                        add(v)

    return violations
