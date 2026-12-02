#!/usr/bin/env python3
"""Validator and diff/ledger gate for wave-team .claude/team-org.json."""

from __future__ import annotations

import argparse
import fnmatch
import json
import posixpath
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


def path_matches_pattern(path: str, pattern: str) -> bool:
    norm_path = normalize_path(path)
    g_segs = tuple(normalize_pattern(pattern))
    if not norm_path or not g_segs:
        return False
    p_segs = tuple(norm_path)

    @lru_cache(maxsize=None)
    def dp(i: int, j: int) -> bool:
        if i == len(p_segs) and j == len(g_segs):
            return True
        if j < len(g_segs) and g_segs[j] == "**":
            if dp(i, j + 1):
                return True
            if i < len(p_segs) and dp(i + 1, j):
                return True
            return False
        if i == len(p_segs) or j == len(g_segs):
            return False
        return fnmatch.fnmatchcase(p_segs[i], g_segs[j]) and dp(i + 1, j + 1)

    return dp(0, 0)


def _is_non_empty_str(val: Any) -> bool:
    return isinstance(val, str) and bool(val.strip())


def _is_valid_glob_list(val: Any, allow_empty: bool = False) -> bool:
    if not isinstance(val, list):
        return False
    if not allow_empty and len(val) == 0:
        return False
    return all(_is_non_empty_str(item) and bool(normalize_pattern(item)) for item in val)


def validate_org_data(data: Any) -> list[str]:
    errors: list[str] = []
    if not isinstance(data, dict):
        return ["org config must be a JSON object"]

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


def cmd_validate(args: argparse.Namespace) -> int:
    data = _load_json(Path(args.org_file))
    errors = validate_org_data(data)
    if errors:
        for err in errors:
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
