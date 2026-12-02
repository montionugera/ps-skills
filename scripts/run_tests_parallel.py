#!/usr/bin/env python3
"""Zero-dependency, swap-aware parallel Python test runner.

Stdlib-only. Runs each `test_*.py` file in parallel using
`concurrent.futures.ProcessPoolExecutor`, isolating per-file output,
printing full tracebacks on failure, and returning non-zero if any fails.

Auto-detects host swap on macOS (`sysctl -n vm.swapusage`):
  - swap >= 85% -> default 2 workers
  - swap < 85%  -> default 4 workers
  - always capped by `os.cpu_count()`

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


def detect_swap_pct() -> float | None:
    if sys.platform != "darwin":
        return None
    try:
        proc = subprocess.run(
            ["sysctl", "-n", "vm.swapusage"],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return parse_swapusage_pct(proc.stdout)


def choose_worker_count(
    requested: int | None = None,
    *,
    swap_pct: float | None = None,
    cpu_count: int | None = None,
) -> int:
    cpus = max(1, cpu_count if cpu_count is not None else (os.cpu_count() or 1))
    if requested is not None:
        return max(1, min(requested, cpus))
    base = 2 if (swap_pct is not None and swap_pct >= 85.0) else 4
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
    n_workers = choose_worker_count(workers, swap_pct=swap_pct)
    n_workers = min(n_workers, len(files))
    effective_runner = resolve_runner(runner)

    swap_label = f"{swap_pct:.1f}%" if swap_pct is not None else "n/a"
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
