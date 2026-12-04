#!/usr/bin/env python3
"""Zero-dependency, swap-aware parallel Python test runner.

Stdlib-only. Runs each `test_*.py` file in parallel using
`concurrent.futures.ProcessPoolExecutor`, isolating per-file output,
printing full tracebacks on failure, and returning non-zero if any fails.

Auto-detects memory pressure on macOS, calibrated like gate_lock.py:
  - free memory < 20% (`memory_pressure -Q`) or >= 16384 MB swapped -> 2 workers
  - otherwise min(8, max(4, cpu_count // 2)) workers
  - always capped by `os.cpu_count()`
A high swap ratio alone is not pressure: macOS keeps swap allocated after pressure ends.

Runner modes (`--runner`):
  - `auto` (default): uses `python3 -m pytest -q <file>` when pytest is installed
    (so pytest-style fixtures/parametrize are never silently skipped), otherwise
    falls back to `python3 -m unittest <module>`.
  - `pytest`: forces `python3 -m pytest -q <file>`.
  - `unittest`: forces `python3 -m unittest <module>`.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import importlib.util
import os
import re
import subprocess
import sys
import time
from pathlib import Path

SKIP_DIRS = {"__pycache__", ".git", ".venv", "venv", "node_modules", ".pytest_cache"}
_SWAP_PAIR = re.compile(r"(total|used)\s*=\s*([0-9]+(?:\.[0-9]+)?)\s*([KMGT])", re.IGNORECASE)
_UNIT_MULT = {"K": 1.0, "M": 1024.0, "G": 1024.0**2, "T": 1024.0**3}
_MEM_FREE = re.compile(r"free percentage:\s*([0-9]+)", re.IGNORECASE)
MEM_FREE_MIN_PCT = 20.0
SWAP_USED_MAX_MB = 16384.0


def parse_swapusage_pct(output: str) -> float | None:
    """Parse macOS `sysctl -n vm.swapusage` output and return used swap percentage."""
    values: dict[str, float] = {}
    for key, num, unit in _SWAP_PAIR.findall(output or ""):
        values[key.lower()] = float(num) * _UNIT_MULT[unit.upper()]
    if "total" not in values or "used" not in values:
        return None
    if values["total"] <= 0:
        return 0.0
    return (values["used"] / values["total"]) * 100.0


def parse_swap_used_mb(output: str) -> float | None:
    values = {k.lower(): float(n) * _UNIT_MULT[u.upper()] for k, n, u in _SWAP_PAIR.findall(output or "")}
    return values["used"] / 1024.0 if "used" in values else None


def parse_mem_free_pct(output: str) -> float | None:
    m = _MEM_FREE.search(output or "")
    return float(m.group(1)) if m else None


def _darwin_output(*cmd: str) -> str | None:
    if sys.platform != "darwin":
        return None
    try:
        proc = subprocess.run(list(cmd), capture_output=True, text=True, check=False, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout if proc.returncode == 0 else None


def detect_swap_pct() -> float | None:
    out = _darwin_output("sysctl", "-n", "vm.swapusage")
    return parse_swapusage_pct(out) if out is not None else None


def detect_pressure() -> tuple[float | None, float | None]:
    """(free memory %, swap used MB) on macOS; (None, None) elsewhere or when unreadable."""
    swap = _darwin_output("sysctl", "-n", "vm.swapusage")
    mem = _darwin_output("memory_pressure", "-Q")
    return (parse_mem_free_pct(mem) if mem is not None else None,
            parse_swap_used_mb(swap) if swap is not None else None)


def choose_worker_count(
    requested: int | None = None,
    *,
    swap_pct: float | None = None,
    cpu_count: int | None = None,
    mem_free_pct: float | None = None,
    swap_used_mb: float | None = None,
) -> int:
    """swap_pct is accepted for old callers but no longer decides: the ratio alone is not pressure."""
    cpus = max(1, cpu_count if cpu_count is not None else (os.cpu_count() or 1))
    if requested is not None:
        return max(1, min(requested, cpus))
    pressured = (mem_free_pct is not None and mem_free_pct < MEM_FREE_MIN_PCT) or (
        swap_used_mb is not None and swap_used_mb >= SWAP_USED_MAX_MB)
    base = 2 if pressured else min(8, max(4, cpus // 2))
    return max(1, min(base, cpus))


def resolve_runner(requested: str) -> str:
    if requested in ("pytest", "unittest"):
        return requested
    return "pytest" if importlib.util.find_spec("pytest") is not None else "unittest"


def discover_test_files(targets: list[str], cwd: Path) -> list[Path]:
    found: list[Path] = []
    seen: set[Path] = set()
    for raw in targets:
        p = Path(raw)
        if not p.is_absolute():
            p = cwd / p
        p = p.resolve()
        if p.is_file():
            if p not in seen:
                seen.add(p)
                found.append(p)
            continue
        if p.is_dir():
            for root, dirs, files in os.walk(p):
                dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
                for fname in sorted(files):
                    if fname.endswith(".py") and (fname.startswith("test_") or fname.endswith("_test.py")):
                        fp = (Path(root) / fname).resolve()
                        if fp not in seen:
                            seen.add(fp)
                            found.append(fp)
    return sorted(found)


def _file_to_module(path: Path, cwd: Path) -> tuple[str, Path]:
    try:
        rel = path.relative_to(cwd.resolve())
        parts = rel.with_suffix("").parts
        if parts and all(part.isidentifier() for part in parts):
            return ".".join(parts), cwd.resolve()
    except ValueError:
        pass
    return path.stem, path.parent


def _run_one_file(task: tuple[str, str, str]) -> dict:
    file_str, cwd_str, runner = task
    path = Path(file_str)
    cwd = Path(cwd_str)
    try:
        display = str(path.relative_to(cwd))
    except ValueError:
        display = str(path)

    if runner == "pytest":
        cmd = [sys.executable, "-m", "pytest", "-q", str(path)]
        run_cwd = cwd
    else:
        mod, run_cwd = _file_to_module(path, cwd)
        cmd = [sys.executable, "-m", "unittest", mod]

    t0 = time.monotonic()
    proc = subprocess.run(cmd, cwd=run_cwd, capture_output=True, text=True, check=False)
    elapsed = time.monotonic() - t0
    return {
        "file": display,
        "returncode": proc.returncode,
        "elapsed": elapsed,
        "stdout": proc.stdout,
        "stderr": proc.stderr,
    }


def run_parallel(
    targets: list[str],
    *,
    cwd: Path | None = None,
    workers: int | None = None,
    runner: str = "auto",
) -> int:
    work_dir = (cwd or Path.cwd()).resolve()
    files = discover_test_files(targets, work_dir)
    if not files:
        print(f"❌ No test_*.py files found in: {', '.join(targets)}", file=sys.stderr)
        return 1

    swap_pct = detect_swap_pct()
    mem_free_pct, swap_used_mb = detect_pressure()
    n_workers = choose_worker_count(workers, swap_pct=swap_pct, mem_free_pct=mem_free_pct, swap_used_mb=swap_used_mb)
    n_workers = min(n_workers, len(files))
    effective_runner = resolve_runner(runner)

    swap_label = f"{swap_pct:.1f}%" if swap_pct is not None else "n/a"
    if mem_free_pct is not None:
        swap_label += f", mem_free={mem_free_pct:.0f}%"
    print(
        f"Running {len(files)} test file(s) with {n_workers} worker(s) "
        f"[runner={effective_runner}, swap={swap_label}]"
    )

    tasks = [(str(f), str(work_dir), effective_runner) for f in files]
    t_start = time.monotonic()
    results: list[dict] = []

    with concurrent.futures.ProcessPoolExecutor(max_workers=n_workers) as pool:
        future_map = {pool.submit(_run_one_file, t): t[0] for t in tasks}
        for fut in concurrent.futures.as_completed(future_map):
            res = fut.result()
            results.append(res)
            status = "PASS" if res["returncode"] == 0 else "FAIL"
            print(f"  [{status}] {res['file']} ({res['elapsed']:.2f}s)")

    wall = time.monotonic() - t_start
    failures = [r for r in results if r["returncode"] != 0]
    passed = len(results) - len(failures)

    if failures:
        print("\n=== FAILURES ===", file=sys.stderr)
        for f in sorted(failures, key=lambda r: r["file"]):
            print(f"\n--- {f['file']} (exit {f['returncode']}) ---", file=sys.stderr)
            if f["stdout"]:
                print(f["stdout"].rstrip(), file=sys.stderr)
            if f["stderr"]:
                print(f["stderr"].rstrip(), file=sys.stderr)

    print(
        f"\nParallel tests: {passed} passed, {len(failures)} failed "
        f"across {len(results)} file(s) in {wall:.2f}s "
        f"(workers={n_workers}, runner={effective_runner}, swap={swap_label})"
    )
    return 1 if failures else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Swap-aware parallel Python test runner.")
    parser.add_argument("targets", nargs="*", default=["tests"], help="Test files or directories")
    parser.add_argument("--workers", type=int, default=None, help="Max worker processes (default: swap-aware)")
    parser.add_argument(
        "--runner",
        choices=("auto", "pytest", "unittest"),
        default="auto",
        help="Test runner backend (default: auto -> pytest if installed, else unittest)",
    )
    args = parser.parse_args(argv)
    return run_parallel(args.targets, workers=args.workers, runner=args.runner)


if __name__ == "__main__":
    sys.exit(main())
