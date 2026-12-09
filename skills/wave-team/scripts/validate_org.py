#!/usr/bin/env python3
"""Validator and diff/ledger gate for wave-team .claude/team-org.json."""

from __future__ import annotations

import argparse
import fnmatch
import json
import posixpath
import re
import shlex
import shutil
import subprocess
import sys
from functools import lru_cache
from pathlib import Path
from typing import Any

VALID_MODEL_TIERS = {"pro", "standard", "flash"}
MAX_LANES = 8
REQUIRED_TOP_LEVEL = (
    "version",
    "repo",
    "orchestrator",
    "lanes",
    "integrator",
    "falsifiers",
    "bypass_threshold",
)
GLOB_METACHARS = set("*?[]")
SHELL_BUILTINS = {
    "cd",
    "true",
    "false",
    ":",
    "echo",
    "export",
    "set",
    "test",
    "[",
    "pwd",
    "env",
    "exec",
    "printf",
}
NOOP_COMMANDS = {"cd", "true", ":", "echo"}
SCRIPT_EXTS = {".py", ".sh", ".bash", ".zsh", ".js", ".ts", ".mjs", ".cjs", ".rb", ".pl"}
ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*$")
TEST_DIR_NAMES = {"test", "tests", "__tests__", "spec", "specs"}


def normalize_pattern(pattern: str) -> list[str]:
    cleaned = pattern.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    is_dir_prefix = cleaned.endswith("/") and cleaned != "/"
    cleaned = cleaned.strip("/")
    if not cleaned:
        return []
    segs = [s for s in cleaned.split("/") if s and s != "."]
    if ".." in segs:
        return []
    if is_dir_prefix and (not segs or segs[-1] != "**"):
        segs.append("**")
    return segs


def normalize_path(path: str) -> list[str] | None:
    cleaned = path.strip().replace("\\", "/")
    if not cleaned:
        return None
    norm = posixpath.normpath(cleaned.lstrip("/"))
    if norm in ("", ".") or norm == ".." or norm.startswith("../"):
        return None
    return [s for s in norm.split("/") if s and s != "."]


def _has_meta(seg: str) -> bool:
    return any(ch in GLOB_METACHARS for ch in seg)


def _literal_prefix(seg: str) -> str:
    out: list[str] = []
    for ch in seg:
        if ch in GLOB_METACHARS:
            break
        out.append(ch)
    return "".join(out)


def _literal_suffix(seg: str) -> str:
    out: list[str] = []
    for ch in reversed(seg):
        if ch in GLOB_METACHARS:
            break
        out.append(ch)
    return "".join(reversed(out))


def segments_overlap(seg_a: str, seg_b: str) -> bool:
    if seg_a == seg_b:
        return True
    meta_a = _has_meta(seg_a)
    meta_b = _has_meta(seg_b)
    if not meta_a and not meta_b:
        return False
    if not meta_a:
        return fnmatch.fnmatchcase(seg_a, seg_b)
    if not meta_b:
        return fnmatch.fnmatchcase(seg_b, seg_a)

    pre_a, pre_b = _literal_prefix(seg_a), _literal_prefix(seg_b)
    if pre_a and pre_b and not (pre_a.startswith(pre_b) or pre_b.startswith(pre_a)):
        return False
    suf_a, suf_b = _literal_suffix(seg_a), _literal_suffix(seg_b)
    if suf_a and suf_b and not (suf_a.endswith(suf_b) or suf_b.endswith(suf_a)):
        return False
    return True


def patterns_overlap(pat_a: str, pat_b: str) -> bool:
    segs_a = tuple(normalize_pattern(pat_a))
    segs_b = tuple(normalize_pattern(pat_b))
    if not segs_a or not segs_b:
        return False

    @lru_cache(maxsize=None)
    def dp(i: int, j: int) -> bool:
        if i == len(segs_a) and j == len(segs_b):
            return True
        if i < len(segs_a) and segs_a[i] == "**":
            if dp(i + 1, j):
                return True
            if j < len(segs_b) and dp(i, j + 1):
                return True
        if j < len(segs_b) and segs_b[j] == "**":
            if dp(i, j + 1):
                return True
            if i < len(segs_a) and dp(i + 1, j):
                return True
        if i == len(segs_a) or j == len(segs_b):
            return False
        return segments_overlap(segs_a[i], segs_b[j]) and dp(i + 1, j + 1)

    return dp(0, 0)


def _seg_to_regex(seg: str) -> str:
    """Translate a single fnmatch glob segment to a regex that never matches '/'."""
    if not _has_meta(seg):
        return re.escape(seg)
    out: list[str] = []
    i = 0
    n = len(seg)
    while i < n:
        c = seg[i]
        i += 1
        if c == "*":
            out.append("[^/]*")
        elif c == "?":
            out.append("[^/]")
        elif c == "[":
            j = i
            if j < n and seg[j] == "!":
                j += 1
            if j < n and seg[j] == "]":
                j += 1
            while j < n and seg[j] != "]":
                j += 1
            if j >= n:
                out.append(r"\[")
            else:
                stuff = seg[i:j].replace("\\", r"\\")
                if stuff.startswith("!"):
                    stuff = "^" + stuff[1:]
                elif stuff.startswith("^"):
                    stuff = "\\" + stuff
                out.append(f"(?!/)[{stuff}]")
                i = j + 1
        else:
            out.append(re.escape(c))
    return "".join(out)


def _collapse_doublestars(segs: tuple[str, ...]) -> tuple[str, ...]:
    out: list[str] = []
    for seg in segs:
        if seg == "**" and out and out[-1] == "**":
            continue
        out.append(seg)
    return tuple(out)


class _CompiledPattern:
    """Fast-path matcher semantically equivalent to segment-DP fnmatchcase."""

    __slots__ = ("kind", "value", "prefix_slash", "regex")

    def __init__(self, pattern: str) -> None:
        raw_segs = normalize_pattern(pattern)
        if not raw_segs:
            self.kind = "empty"
            self.value = ""
            self.prefix_slash = ""
            self.regex = None
            return

        segs = _collapse_doublestars(tuple(raw_segs))
        if segs == ("**",):
            self.kind = "any"
            self.value = ""
            self.prefix_slash = ""
            self.regex = None
            return

        has_ds = "**" in segs
        if not has_ds and not any(_has_meta(s) for s in segs):
            self.kind = "exact"
            self.value = "/".join(segs)
            self.prefix_slash = ""
            self.regex = None
            return

        if (
            segs[-1] == "**"
            and "**" not in segs[:-1]
            and not any(_has_meta(s) for s in segs[:-1])
        ):
            self.kind = "prefix"
            self.value = "/".join(segs[:-1])
            self.prefix_slash = self.value + "/"
            self.regex = None
            return

        parts: list[str] = [r"\A"]
        last_idx = len(segs) - 1
        for idx, seg in enumerate(segs):
            if seg == "**":
                if idx == 0:
                    parts.append("(?:.+/)?")
                elif idx == last_idx:
                    parts.append("(?:/.*)?")
                else:
                    parts.append("(?:/|/.+/)")
            else:
                if idx > 0 and segs[idx - 1] != "**":
                    parts.append("/")
                parts.append(_seg_to_regex(seg))
        parts.append(r"\Z")
        self.kind = "regex"
        self.value = ""
        self.prefix_slash = ""
        self.regex = re.compile("".join(parts))

    def match_norm(self, norm_str: str) -> bool:
        kind = self.kind
        if kind == "prefix":
            return norm_str.startswith(self.prefix_slash) or norm_str == self.value
        if kind == "exact":
            return norm_str == self.value
        if kind == "any":
            return bool(norm_str)
        if kind == "regex":
            return self.regex.match(norm_str) is not None  # type: ignore[union-attr]
        return False


@lru_cache(maxsize=4096)
def _compile_pattern(pattern: str) -> _CompiledPattern:
    return _CompiledPattern(pattern)


def _normalize_path_str(path: str) -> str | None:
    segs = normalize_path(path)
    if not segs:
        return None
    return "/".join(segs)


def path_matches_pattern(path: str, pattern: str) -> bool:
    norm_str = _normalize_path_str(path)
    if not norm_str:
        return False
    return _compile_pattern(pattern).match_norm(norm_str)


def _is_non_empty_str(val: Any) -> bool:
    return isinstance(val, str) and bool(val.strip())


def _is_valid_glob_list(val: Any, allow_empty: bool = False) -> bool:
    if not isinstance(val, list):
        return False
    if not allow_empty and len(val) == 0:
        return False
    return all(_is_non_empty_str(item) and bool(normalize_pattern(item)) for item in val)


def _split_shell_segments(cmd: str) -> list[str]:
    segments: list[str] = []
    buf: list[str] = []
    in_single = False
    in_double = False
    escape = False
    i = 0
    n = len(cmd)
    while i < n:
        ch = cmd[i]
        if escape:
            buf.append(ch)
            escape = False
            i += 1
            continue
        if ch == "\\" and not in_single:
            buf.append(ch)
            escape = True
            i += 1
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            buf.append(ch)
            i += 1
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            buf.append(ch)
            i += 1
            continue
        if not in_single and not in_double:
            if cmd[i : i + 2] in ("&&", "||"):
                seg = "".join(buf).strip()
                if seg:
                    segments.append(seg)
                buf = []
                i += 2
                continue
            if ch in (";", "|"):
                seg = "".join(buf).strip()
                if seg:
                    segments.append(seg)
                buf = []
                i += 1
                continue
        buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        segments.append(tail)
    return segments


def _strip_env_prefix(tokens: list[str]) -> list[str]:
    idx = 0
    while idx < len(tokens) and ENV_ASSIGN_RE.match(tokens[idx]):
        idx += 1
    return tokens[idx:]


def _is_fake_visual_qa_cmd(cmd: str) -> bool:
    segments = _split_shell_segments(cmd)
    real_segments: list[list[str]] = []
    for seg in segments:
        try:
            tokens = _strip_env_prefix(shlex.split(seg))
        except ValueError:
            tokens = _strip_env_prefix(seg.split())
        if not tokens:
            continue
        if tokens[0] in NOOP_COMMANDS:
            continue
        real_segments.append(tokens)
    if not real_segments:
        return False
    return all(
        any(Path(tok).name == "validate_org.py" for tok in tokens)
        for tokens in real_segments
    )


def validate_org_data(data: Any, *, allow_unfilled: bool = False) -> list[str]:
    errors: list[str] = []
    if not isinstance(data, dict):
        return ["org config must be a JSON object"]

    if "unfilled" in data:
        if not isinstance(data["unfilled"], bool):
            errors.append("unfilled must be a boolean")
        elif data["unfilled"] and not allow_unfilled:
            errors.append(
                "org config has unfilled=true; tailor via 'wave-team init' and remove unfilled (or pass --allow-unfilled)"
            )

    for field in REQUIRED_TOP_LEVEL:
        if field not in data:
            errors.append(f"missing required top-level field: {field}")

    if "version" in data and (
        isinstance(data["version"], bool)
        or not isinstance(data["version"], int)
        or data["version"] < 1
    ):
        errors.append("version must be a positive integer")

    if "repo" in data and not _is_non_empty_str(data["repo"]):
        errors.append("repo must be a non-empty string")

    bt = data.get("bypass_threshold")
    if "bypass_threshold" in data:
        if not isinstance(bt, dict):
            errors.append("bypass_threshold must be an object")
        else:
            for key in ("max_lines", "max_files"):
                val = bt.get(key)
                if isinstance(val, bool) or not isinstance(val, int) or val < 0:
                    errors.append(f"bypass_threshold.{key} must be a non-negative integer")

    orch = data.get("orchestrator")
    if "orchestrator" in data:
        if not isinstance(orch, dict):
            errors.append("orchestrator must be an object")
        else:
            if not _is_non_empty_str(orch.get("role")):
                errors.append("orchestrator.role must be a non-empty string")
            if orch.get("edits_code") is not False:
                errors.append("orchestrator.edits_code must be false")

    lanes = data.get("lanes")
    seen_lane_ids: set[str] = set()
    ownership_groups: list[tuple[str, list[str]]] = []

    if "lanes" in data:
        if not isinstance(lanes, list) or len(lanes) == 0:
            errors.append("lanes must be a non-empty array")
        else:
            if len(lanes) > MAX_LANES:
                errors.append(f"lanes exceeds max cap of {MAX_LANES} (got {len(lanes)})")
            for idx, lane in enumerate(lanes):
                prefix = f"lanes[{idx}]"
                if not isinstance(lane, dict):
                    errors.append(f"{prefix} must be an object")
                    continue
                lane_id = lane.get("id")
                if not _is_non_empty_str(lane_id):
                    errors.append(f"{prefix}.id must be a non-empty string")
                    lane_label = prefix
                else:
                    lane_label = f"lane:{lane_id}"
                    if lane_id == "integrator":
                        errors.append("lane id 'integrator' is reserved")
                    if lane_id in seen_lane_ids:
                        errors.append(f"duplicate lane id: {lane_id}")
                    seen_lane_ids.add(lane_id)
                if not _is_non_empty_str(lane.get("role")):
                    errors.append(f"{lane_label}.role must be a non-empty string")
                if not _is_valid_glob_list(lane.get("owns"), allow_empty=False):
                    errors.append(
                        f"{lane_label}.owns must be a non-empty list of valid glob strings"
                    )
                else:
                    ownership_groups.append((lane_label, lane["owns"]))
                if "forbidden" not in lane or not _is_valid_glob_list(
                    lane.get("forbidden"), allow_empty=False
                ):
                    errors.append(
                        f"{lane_label}.forbidden is required and must be a non-empty list of valid glob strings"
                    )
                if not _is_non_empty_str(lane.get("verify_cmd")):
                    errors.append(f"{lane_label}.verify_cmd must be a non-empty string")
                if lane.get("model_tier") not in VALID_MODEL_TIERS:
                    errors.append(
                        f"{lane_label}.model_tier must be one of {sorted(VALID_MODEL_TIERS)}"
                    )

    integrator = data.get("integrator")
    if "integrator" in data:
        if not isinstance(integrator, dict):
            errors.append("integrator must be an object")
        else:
            if not _is_non_empty_str(integrator.get("role")):
                errors.append("integrator.role must be a non-empty string")
            if not _is_valid_glob_list(integrator.get("owns"), allow_empty=False):
                errors.append(
                    "integrator.owns must be a non-empty list of valid glob strings"
                )
            else:
                ownership_groups.append(("integrator", integrator["owns"]))
                if not any(
                    path_matches_pattern(".claude/team-org.json", pat)
                    for pat in integrator["owns"]
                ):
                    errors.append(
                        "integrator.owns must cover '.claude/team-org.json' (required for Mode 3 update)"
                    )
            if not _is_non_empty_str(integrator.get("build_cmd")):
                errors.append("integrator.build_cmd must be a non-empty string")

    falsifiers = data.get("falsifiers")
    if "falsifiers" in data:
        if not isinstance(falsifiers, list) or len(falsifiers) == 0:
            errors.append("falsifiers must be a non-empty array")
        else:
            for idx, falsifier in enumerate(falsifiers):
                prefix = f"falsifiers[{idx}]"
                if not isinstance(falsifier, dict):
                    errors.append(f"{prefix} must be an object")
                    continue
                if not _is_non_empty_str(falsifier.get("id")):
                    errors.append(f"{prefix}.id must be a non-empty string")
                if not _is_non_empty_str(falsifier.get("kind")):
                    errors.append(f"{prefix}.kind must be a non-empty string")
                if not _is_non_empty_str(falsifier.get("gate_cmd")):
                    errors.append(f"{prefix}.gate_cmd must be a non-empty string")
                if (
                    _is_non_empty_str(falsifier.get("kind"))
                    and falsifier["kind"].strip().lower() == "visual-qa"
                    and _is_non_empty_str(falsifier.get("gate_cmd"))
                    and _is_fake_visual_qa_cmd(falsifier["gate_cmd"])
                ):
                    errors.append(
                        f"{prefix}: visual-qa falsifier gate_cmd cannot only run validate_org.py"
                    )
                if falsifier.get("model_tier") not in VALID_MODEL_TIERS:
                    errors.append(
                        f"{prefix}.model_tier must be one of {sorted(VALID_MODEL_TIERS)}"
                    )
                if not isinstance(falsifier.get("veto"), bool):
                    errors.append(f"{prefix}.veto must be a boolean")

    for i in range(len(ownership_groups)):
        owner_a, pats_a = ownership_groups[i]
        for j in range(i + 1, len(ownership_groups)):
            owner_b, pats_b = ownership_groups[j]
            for pa in pats_a:
                for pb in pats_b:
                    if patterns_overlap(pa, pb):
                        errors.append(
                            f"ownership overlap between {owner_a} ({pa!r}) and {owner_b} ({pb!r})"
                        )

    return errors


def check_diff_files(
    data: dict[str, Any], lane_id: str, files: list[str]
) -> list[str]:
    if lane_id == "integrator":
        integrator = data.get("integrator")
        if not isinstance(integrator, dict):
            return ["integrator section missing in org config"]
        owns = integrator.get("owns", [])
        forbidden = integrator.get("forbidden", [])
    else:
        target = None
        for lane in data.get("lanes", []):
            if isinstance(lane, dict) and lane.get("id") == lane_id:
                target = lane
                break
        if target is None:
            return [f"unknown lane id: {lane_id}"]
        owns = target.get("owns", [])
        forbidden = target.get("forbidden", [])

    violations: list[str] = []
    for raw_path in files:
        cleaned = raw_path.strip()
        if not cleaned:
            continue
        if normalize_path(cleaned) is None:
            violations.append(f"out-of-bounds invalid path touched by {lane_id}: {cleaned}")
            continue
        matched_forbidden = [p for p in forbidden if path_matches_pattern(cleaned, p)]
        if matched_forbidden:
            violations.append(
                f"forbidden file touched by {lane_id}: {cleaned} (matched {matched_forbidden[0]!r})"
            )
            continue
        if not any(path_matches_pattern(cleaned, p) for p in owns):
            violations.append(f"out-of-bounds file touched by {lane_id}: {cleaned}")
    return violations


def check_ledger_data(data: Any) -> list[str]:
    if not isinstance(data, dict):
        return ["ledger must be a JSON object"]
    trips: list[str] = []

    if "defect_fingerprints" in data and not isinstance(
        data["defect_fingerprints"], (list, dict)
    ):
        trips.append("ledger.defect_fingerprints must be a list or object")

    regressions = data.get("regressions", 0)
    if isinstance(regressions, bool) or not isinstance(regressions, int) or regressions < 0:
        trips.append("ledger.regressions must be a non-negative integer")
    elif regressions >= 2:
        trips.append(f"3-strike breaker tripped: regressions={regressions} (>= 2)")

    strike_count = data.get("strike_count", 0)
    if isinstance(strike_count, bool):
        trips.append("ledger.strike_count must be a non-negative integer or object")
    elif isinstance(strike_count, int):
        if strike_count < 0:
            trips.append("ledger.strike_count must be a non-negative integer")
        elif strike_count >= 3:
            trips.append(f"3-strike breaker tripped: strike_count={strike_count} (>= 3)")
    elif isinstance(strike_count, dict):
        for defect_cls, count in strike_count.items():
            if isinstance(count, bool) or not isinstance(count, int) or count < 0:
                trips.append(
                    f"ledger.strike_count[{defect_cls!r}] must be a non-negative integer"
                )
            elif count >= 3:
                trips.append(
                    f"3-strike breaker tripped for {defect_cls!r}: strike_count={count} (>= 3)"
                )
    else:
        trips.append("ledger.strike_count must be a non-negative integer or object")

    return trips


def _load_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        print(f"error: cannot read {path}: {exc}", file=sys.stderr)
        sys.exit(2)
    except json.JSONDecodeError as exc:
        print(f"error: invalid JSON in {path}: {exc}", file=sys.stderr)
        sys.exit(2)


def _git_diff_files(base: str, cwd: str | None = None) -> list[str]:
    diff_proc = subprocess.run(
        ["git", "-c", "core.quotepath=false", "diff", "--name-only", "-z", base],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    if diff_proc.returncode != 0:
        err = diff_proc.stderr.strip() or f"git diff exited {diff_proc.returncode}"
        print(f"error: {err}", file=sys.stderr)
        sys.exit(2)

    untracked_proc = subprocess.run(
        [
            "git",
            "-c",
            "core.quotepath=false",
            "ls-files",
            "--others",
            "--exclude-standard",
            "-z",
        ],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    if untracked_proc.returncode != 0:
        err = untracked_proc.stderr.strip() or f"git ls-files exited {untracked_proc.returncode}"
        print(f"error: {err}", file=sys.stderr)
        sys.exit(2)

    files: list[str] = []
    seen: set[str] = set()
    for raw in diff_proc.stdout.split("\0") + untracked_proc.stdout.split("\0"):
        if raw and raw not in seen:
            seen.add(raw)
            files.append(raw)
    return files


def _is_test_file(rel_path: str) -> bool:
    segs = normalize_path(rel_path)
    if not segs:
        return False
    if any(seg.lower() in TEST_DIR_NAMES for seg in segs[:-1]):
        return True
    name = segs[-1].lower()
    return (
        name.startswith("test_")
        or "_test." in name
        or ".test." in name
        or ".spec." in name
        or "_spec." in name
    )


def _collect_repo_files(
    repo_root: Path, ref: str | None = None
) -> tuple[list[str], list[str], str | None]:
    if not repo_root.is_dir():
        return [], [], f"repo root does not exist or is not a directory: {repo_root}"

    if ref is not None:
        proc = subprocess.run(
            ["git", "-c", "core.quotepath=false", "ls-tree", "-r", "--name-only", "-z", ref],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            err = proc.stderr.strip() or f"git ls-tree exited {proc.returncode}"
            return [], [], f"git ls-tree failed for ref {ref!r}: {err}"
        tracked = [f for f in proc.stdout.split("\0") if f]
        return tracked, tracked, None

    in_git = subprocess.run(
        ["git", "-c", "core.quotepath=false", "rev-parse", "--is-inside-work-tree"],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        check=False,
    )
    if in_git.returncode == 0 and in_git.stdout.strip() == "true":
        tr_proc = subprocess.run(
            ["git", "-c", "core.quotepath=false", "ls-files", "-z"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            check=False,
        )
        un_proc = subprocess.run(
            [
                "git",
                "-c",
                "core.quotepath=false",
                "ls-files",
                "--others",
                "--exclude-standard",
                "-z",
            ],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            check=False,
        )
        if tr_proc.returncode == 0 and un_proc.returncode == 0:
            tracked = [f for f in tr_proc.stdout.split("\0") if f]
            untracked = [f for f in un_proc.stdout.split("\0") if f]
            all_files = list(dict.fromkeys(tracked + untracked))
            return all_files, tracked, None

    all_files = []
    for path in sorted(repo_root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(repo_root).as_posix()
        parts = rel.split("/")
        if ".git" in parts or "__pycache__" in parts:
            continue
        all_files.append(rel)
    return all_files, all_files, None


def _build_ref_dirs(files: list[str]) -> set[str]:
    dirs: set[str] = {"."}
    for f in files:
        parts = f.split("/")
        for i in range(1, len(parts)):
            dirs.add("/".join(parts[:i]))
    return dirs


def _path_exists_in_repo(
    rel_target: str,
    cur_rel: str,
    repo_root: Path,
    ref_files: set[str] | None,
    ref_dirs: set[str] | None,
    *,
    expect_dir: bool = False,
) -> bool:
    joined = rel_target if cur_rel in ("", ".") else f"{cur_rel}/{rel_target}"
    norm = posixpath.normpath(joined)
    if norm == ".." or norm.startswith("../"):
        return False
    if ref_files is not None and ref_dirs is not None:
        if expect_dir:
            return norm in ref_dirs
        return norm in ref_files or norm in ref_dirs
    target = repo_root if norm == "." else repo_root / norm
    return target.is_dir() if expect_dir else target.exists()


def _validate_command(
    cmd: str,
    label: str,
    repo_root: Path,
    ref_files: set[str] | None,
    ref_dirs: set[str] | None,
) -> list[str]:
    errors: list[str] = []
    cur_rel = "."
    for seg in _split_shell_segments(cmd):
        try:
            tokens = _strip_env_prefix(shlex.split(seg))
        except ValueError as exc:
            errors.append(f"{label}: invalid shell syntax: {exc}")
            continue
        if not tokens:
            continue

        exe = tokens[0]
        rest = tokens[1:]

        if exe == "cd":
            if rest and not rest[0].startswith("-"):
                target_dir = rest[0]
                if not target_dir.startswith("/"):
                    if not _path_exists_in_repo(
                        target_dir, cur_rel, repo_root, ref_files, ref_dirs, expect_dir=True
                    ):
                        errors.append(f"{label}: missing directory for cd: {target_dir!r}")
                    else:
                        joined = target_dir if cur_rel == "." else f"{cur_rel}/{target_dir}"
                        cur_rel = posixpath.normpath(joined)
            continue

        if "/" in exe:
            if exe.startswith("/"):
                if not Path(exe).exists():
                    errors.append(f"{label}: missing executable {exe!r}")
            elif not _path_exists_in_repo(
                exe, cur_rel, repo_root, ref_files, ref_dirs, expect_dir=False
            ):
                errors.append(f"{label}: missing repo-relative script {exe!r}")
        elif exe not in SHELL_BUILTINS:
            if shutil.which(exe) is None:
                errors.append(f"{label}: executable not found on PATH: {exe!r}")

        i = 0
        while i < len(rest):
            tok = rest[i]
            if tok in ("-c", "-e", "--eval"):
                break
            if tok in ("-m", "-k"):
                i += 2
                continue
            if tok.startswith("-"):
                i += 1
                continue
            candidate = tok.split("::", 1)[0]
            if (
                not candidate
                or "://" in candidate
                or "..." in candidate
                or any(ch in "*?[]${}=" for ch in candidate)
            ):
                i += 1
                continue
            is_rel_path = (
                ("/" in candidate and not candidate.startswith("/"))
                or Path(candidate).suffix in SCRIPT_EXTS
            )
            if is_rel_path and not _path_exists_in_repo(
                candidate, cur_rel, repo_root, ref_files, ref_dirs, expect_dir=False
            ):
                errors.append(f"{label}: missing repo-relative script/path {candidate!r}")
            i += 1

    return errors


def validate_repo_context(
    data: dict[str, Any], repo_root: Path, *, ref: str | None = None
) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    warnings: list[str] = []

    all_files, tracked_files, collect_err = _collect_repo_files(repo_root, ref=ref)
    if collect_err is not None:
        return [collect_err], []

    ref_files = set(tracked_files) if ref is not None else None
    ref_dirs = _build_ref_dirs(tracked_files) if ref is not None else None

    norm_all = [n for f in all_files if (n := _normalize_path_str(f))]
    norm_tracked = [n for f in tracked_files if (n := _normalize_path_str(f))]

    lanes = data.get("lanes", [])
    integrator = data.get("integrator", {})
    falsifiers = data.get("falsifiers", [])

    lane_matchers: list[tuple[dict[str, Any], list[_CompiledPattern]]] = []
    for lane in lanes:
        lane_label = f"lane:{lane['id']}"
        compiled_owns = [_compile_pattern(pat) for pat in lane["owns"]]
        lane_matchers.append((lane, compiled_owns))
        for pat, matcher in zip(lane["owns"], compiled_owns):
            if not any(matcher.match_norm(f) for f in norm_all):
                errors.append(f"dead glob in {lane_label}.owns: {pat!r} matches 0 files")
        errors.extend(
            _validate_command(
                lane["verify_cmd"], f"{lane_label}.verify_cmd", repo_root, ref_files, ref_dirs
            )
        )

    integrator_matchers = [_compile_pattern(pat) for pat in integrator["owns"]]
    for pat, matcher in zip(integrator["owns"], integrator_matchers):
        if not any(matcher.match_norm(f) for f in norm_all):
            errors.append(f"dead glob in integrator.owns: {pat!r} matches 0 files")
    errors.extend(
        _validate_command(
            integrator["build_cmd"], "integrator.build_cmd", repo_root, ref_files, ref_dirs
        )
    )

    for idx, falsifier in enumerate(falsifiers):
        errors.extend(
            _validate_command(
                falsifier["gate_cmd"],
                f"falsifiers[{idx}].gate_cmd",
                repo_root,
                ref_files,
                ref_dirs,
            )
        )

    all_matchers = [m for _, ms in lane_matchers for m in ms] + integrator_matchers
    if tracked_files:
        exact_owned = {m.value for m in all_matchers if m.kind == "exact"}
        non_exact = [m for m in all_matchers if m.kind != "exact"]
        unowned_count = 0
        for f in norm_tracked:
            if f in exact_owned or any(m.match_norm(f) for m in non_exact):
                continue
            unowned_count += 1
        unowned_count += len(tracked_files) - len(norm_tracked)
        if unowned_count / len(tracked_files) > 0.20:
            pct = (unowned_count / len(tracked_files)) * 100.0
            warnings.append(
                f"{unowned_count}/{len(tracked_files)} ({pct:.1f}%) tracked repo files are unowned (>20%)"
            )

    test_all = [f for f in norm_all if _is_test_file(f)]
    for lane, compiled_owns in lane_matchers:
        if not any(any(m.match_norm(f) for m in compiled_owns) for f in test_all):
            warnings.append(f"lane:{lane['id']} has no test files in owns")

    return errors, warnings


def cmd_validate(args: argparse.Namespace) -> int:
    data = _load_json(Path(args.org_file))
    errors = validate_org_data(data, allow_unfilled=args.allow_unfilled)
    if errors:
        for err in errors:
            print(f"FAIL: {err}", file=sys.stderr)
        return 2

    if args.repo_root is not None or args.ref is not None:
        repo_root = Path(args.repo_root) if args.repo_root is not None else Path(".")
        repo_errors, repo_warnings = validate_repo_context(data, repo_root, ref=args.ref)
        for warn in repo_warnings:
            print(f"WARN: {warn}", file=sys.stderr)
        if repo_errors:
            for err in repo_errors:
                print(f"FAIL: {err}", file=sys.stderr)
            return 2

    print(f"OK: {args.org_file} ({len(data['lanes'])} lane(s), 0 overlaps)")
    return 0


def cmd_check_diff(args: argparse.Namespace) -> int:
    data = _load_json(Path(args.org))
    schema_errors = validate_org_data(data)
    if schema_errors:
        for err in schema_errors:
            print(f"FAIL (org): {err}", file=sys.stderr)
        return 2

    if args.files is not None:
        files = list(args.files)
    else:
        base = args.base or "HEAD"
        files = _git_diff_files(base, cwd=args.cwd)

    violations = check_diff_files(data, args.lane, files)
    if violations:
        for v in violations:
            print(f"FAIL: {v}", file=sys.stderr)
        return 2
    print(f"OK: {args.lane} ({len(files)} file(s) within scope)")
    return 0


def cmd_check_ledger(args: argparse.Namespace) -> int:
    path = Path(args.ledger_file)
    if not path.exists():
        print(f"OK: {path} (no ledger yet)")
        return 0
    data = _load_json(path)
    trips = check_ledger_data(data)
    if trips:
        for t in trips:
            print(f"STOP: {t}", file=sys.stderr)
        return 2
    print(f"OK: {path} (within strike budget)")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="validate_org.py",
        description="Validate wave-team org config, diff scope, and 3-strike ledger.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_val = sub.add_parser("validate", help="Validate team-org.json schema and disjointness")
    p_val.add_argument("org_file", help="Path to team-org.json")
    p_val.add_argument(
        "--allow-unfilled",
        action="store_true",
        help="Allow org configs marked with unfilled=true (e.g. psrw init stub)",
    )
    p_val.add_argument(
        "--repo-root",
        help="Repository root directory for dead-glob, command, and coverage checks",
    )
    p_val.add_argument(
        "--ref",
        help="Optional git ref to inspect via git ls-tree instead of working tree",
    )
    p_val.set_defaults(func=cmd_validate)

    p_diff = sub.add_parser("check-diff", help="Verify modified files stay inside lane ownership")
    p_diff.add_argument("--org", required=True, help="Path to team-org.json")
    p_diff.add_argument("--lane", required=True, help="Lane id (or 'integrator')")
    group = p_diff.add_mutually_exclusive_group()
    group.add_argument("--base", help="Git base ref/SHA for git diff + untracked files")
    group.add_argument("--files", nargs="*", help="Explicit list of modified file paths")
    p_diff.add_argument("--cwd", help="Working directory for git diff")
    p_diff.set_defaults(func=cmd_check_diff)

    p_ledger = sub.add_parser("check-ledger", help="Check wave-ledger.json 3-strike circuit breaker")
    p_ledger.add_argument("ledger_file", help="Path to wave-ledger.json")
    p_ledger.set_defaults(func=cmd_check_ledger)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
