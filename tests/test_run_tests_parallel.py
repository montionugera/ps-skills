"""Unit tests for scripts/run_tests_parallel.py."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import run_tests_parallel as rtp  # noqa: E402


def test_parse_swapusage_pct():
    out = "total = 7168.00M  used = 6084.38M  free = 1083.62M  (encrypted)"
    pct = rtp.parse_swapusage_pct(out)
    assert pct is not None
    assert abs(pct - (6084.38 / 7168.00) * 100.0) < 0.01

    assert rtp.parse_swapusage_pct("total = 0.00M  used = 0.00M  free = 0.00M") == 0.0
    assert rtp.parse_swapusage_pct("total = 2.00G  used = 1024.00M  free = 1.00G") == 50.0
    assert rtp.parse_swapusage_pct("unparseable") is None


def test_choose_worker_count_pressure_aware():
    assert rtp.choose_worker_count(None, swap_pct=90.0, cpu_count=14, mem_free_pct=49.0, swap_used_mb=9000.0) == 7
    assert rtp.choose_worker_count(None, swap_pct=90.0, cpu_count=8) == 4
    assert rtp.choose_worker_count(None, cpu_count=14, mem_free_pct=19.0) == 2
    assert rtp.choose_worker_count(None, cpu_count=14, mem_free_pct=20.0) == 7
    assert rtp.choose_worker_count(None, cpu_count=14, mem_free_pct=60.0, swap_used_mb=16384.0) == 2
    assert rtp.choose_worker_count(None, cpu_count=32) == 8
    assert rtp.choose_worker_count(None, swap_pct=10.0, cpu_count=2) == 2
    assert rtp.choose_worker_count(6, swap_pct=95.0, cpu_count=4) == 4


def test_parse_pressure_outputs():
    assert rtp.parse_mem_free_pct("System-wide memory free percentage: 49%") == 49.0
    assert rtp.parse_mem_free_pct("garbage") is None
    assert rtp.parse_swap_used_mb("total = 20480.00M  used = 2.00G  free = 18.00G") == 2048.0
    assert rtp.parse_swap_used_mb("garbage") is None


def test_run_parallel_unittest_pass_and_fail(tmp_path: Path, capsys):
    tdir = tmp_path / "suite"
    tdir.mkdir()
    (tdir / "test_ok_one.py").write_text(
        "import unittest\nclass T1(unittest.TestCase):\n    def test_a(self): self.assertEqual(1, 1)\n"
    )
    (tdir / "test_ok_two.py").write_text(
        "import unittest\nclass T2(unittest.TestCase):\n    def test_b(self): self.assertTrue(True)\n"
    )
    rc = rtp.run_parallel([str(tdir)], cwd=tmp_path, workers=2, runner="unittest")
    assert rc == 0
    out = capsys.readouterr().out
    assert "2 passed, 0 failed" in out

    (tdir / "test_boom.py").write_text(
        "import unittest\nclass TB(unittest.TestCase):\n    def test_fail(self): self.assertEqual(1, 2)\n"
    )
    rc_fail = rtp.run_parallel([str(tdir)], cwd=tmp_path, workers=2, runner="unittest")
    assert rc_fail == 1
    captured = capsys.readouterr()
    assert "2 passed, 1 failed" in captured.out
    assert "AssertionError" in captured.err
    assert "test_boom.py" in captured.err


def test_run_parallel_empty_dir_fails_closed(tmp_path: Path):
    empty = tmp_path / "empty"
    empty.mkdir()
    assert rtp.run_parallel([str(empty)], cwd=tmp_path, workers=2, runner="unittest") == 1


def test_discover_suffix_and_hyphenated_unittest_dir(tmp_path: Path):
    hdir = tmp_path / "my-skill" / "tests"
    hdir.mkdir(parents=True)
    (hdir / "foo_test.py").write_text(
        "import unittest\nclass TF(unittest.TestCase):\n    def test_ok(self): self.assertTrue(True)\n"
    )
    found = rtp.discover_test_files([str(hdir)], tmp_path)
    assert [p.name for p in found] == ["foo_test.py"]
    assert rtp.run_parallel([str(hdir)], cwd=tmp_path, workers=1, runner="unittest") == 0
