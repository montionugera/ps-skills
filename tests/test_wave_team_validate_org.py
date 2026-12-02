import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "skills" / "wave-team" / "scripts" / "validate_org.py"


def base_org() -> dict:
    return {
        "version": 1,
        "repo": "example-repo",
        "archetype": "web-app",
        "bypass_threshold": {"max_lines": 250, "max_files": 3},
        "orchestrator": {"role": "chief_of_staff", "edits_code": False},
        "lanes": [
            {
                "id": "lane-a",
                "role": "Domain A Specialist",
                "owns": ["src/domain_a/**"],
                "forbidden": ["src/index.ts", "package.json", "README.md"],
                "verify_cmd": "pytest tests/domain_a -q",
                "model_tier": "standard",
            },
            {
                "id": "lane-b",
                "role": "Domain B Specialist",
                "owns": ["src/domain_b/**"],
                "forbidden": ["src/index.ts", "package.json", "README.md"],
                "verify_cmd": "pytest tests/domain_b -q",
                "model_tier": "flash",
            },
        ],
        "integrator": {
            "role": "Integrator",
            "owns": ["src/index.ts", "package.json", "README.md"],
            "build_cmd": "pnpm build",
        },
        "falsifiers": [
            {
                "id": "code-falsifier",
                "kind": "aios-review-chain",
                "gate_cmd": "python3 scripts/falsifier_gate.py",
                "model_tier": "pro",
                "veto": True,
            }
        ],
        "known_traps": [],
    }


def run_cli(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True,
        text=True,
        check=False,
    )


class TestWaveTeamValidateOrg(unittest.TestCase):
    def _write_json(self, tmpdir: str, name: str, payload: dict) -> Path:
        path = Path(tmpdir) / name
        path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        return path

    def test_valid_org_passes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            org_path = self._write_json(tmp, "team-org.json", base_org())
            res = run_cli("validate", str(org_path))
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn("OK:", res.stdout)

    def test_missing_or_empty_forbidden_fails_exit_2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            org_missing = base_org()
            del org_missing["lanes"][0]["forbidden"]
            res = run_cli("validate", str(self._write_json(tmp, "m.json", org_missing)))
            self.assertEqual(res.returncode, 2)
            self.assertIn("forbidden", res.stderr)

            org_empty = base_org()
            org_empty["lanes"][0]["forbidden"] = []
            res_empty = run_cli("validate", str(self._write_json(tmp, "e.json", org_empty)))
            self.assertEqual(res_empty.returncode, 2)
            self.assertIn("forbidden", res_empty.stderr)

    def test_orchestrator_edits_code_true_fails_exit_2(self) -> None:
        org = base_org()
        org["orchestrator"]["edits_code"] = True
        with tempfile.TemporaryDirectory() as tmp:
            org_path = self._write_json(tmp, "team-org.json", org)
            res = run_cli("validate", str(org_path))
            self.assertEqual(res.returncode, 2)
            self.assertIn("edits_code", res.stderr)

    def test_reserved_integrator_lane_id_and_duplicates_fail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            org_res = base_org()
            org_res["lanes"][0]["id"] = "integrator"
            res = run_cli("validate", str(self._write_json(tmp, "r.json", org_res)))
            self.assertEqual(res.returncode, 2)
            self.assertIn("reserved", res.stderr)

            org_dup = base_org()
            org_dup["lanes"][1]["id"] = "lane-a"
            res_dup = run_cli("validate", str(self._write_json(tmp, "d.json", org_dup)))
            self.assertEqual(res_dup.returncode, 2)
            self.assertIn("duplicate lane id", res_dup.stderr)

    def test_invalid_globs_dot_and_dotdot_fail(self) -> None:
        for bad_glob in (".", "./", "/", "src/../README.md"):
            org = base_org()
            org["lanes"][0]["owns"] = [bad_glob]
            with tempfile.TemporaryDirectory() as tmp:
                res = run_cli("validate", str(self._write_json(tmp, "b.json", org)))
                self.assertEqual(res.returncode, 2, f"expected exit 2 for {bad_glob!r}")

    def test_lanes_over_cap_fails_exit_2(self) -> None:
        org = base_org()
        org["lanes"] = [
            {
                "id": f"lane-{i}",
                "role": f"Role {i}",
                "owns": [f"src/d{i}/**"],
                "forbidden": ["README.md"],
                "verify_cmd": "true",
                "model_tier": "flash",
            }
            for i in range(9)
        ]
        with tempfile.TemporaryDirectory() as tmp:
            org_path = self._write_json(tmp, "team-org.json", org)
            res = run_cli("validate", str(org_path))
            self.assertEqual(res.returncode, 2)
            self.assertIn("max cap of 8", res.stderr)

    def test_overlap_between_lanes_and_bracket_globs_fail_exit_2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            org = base_org()
            org["lanes"][1]["owns"] = ["src/domain_a/sub/**"]
            res = run_cli("validate", str(self._write_json(tmp, "o.json", org)))
            self.assertEqual(res.returncode, 2)
            self.assertIn("ownership overlap", res.stderr)

            org_br = base_org()
            org_br["lanes"][0]["owns"] = ["src/[ab].py"]
            org_br["lanes"][1]["owns"] = ["src/[bc].py"]
            res_br = run_cli("validate", str(self._write_json(tmp, "br.json", org_br)))
            self.assertEqual(res_br.returncode, 2)
            self.assertIn("ownership overlap", res_br.stderr)

    def test_overlap_with_integrator_fails_exit_2(self) -> None:
        org = base_org()
        org["lanes"][0]["owns"] = ["src/**"]
        with tempfile.TemporaryDirectory() as tmp:
            org_path = self._write_json(tmp, "team-org.json", org)
            res = run_cli("validate", str(org_path))
            self.assertEqual(res.returncode, 2)
            self.assertIn("ownership overlap", res.stderr)
            self.assertIn("integrator", res.stderr)

    def test_disjoint_extension_globs_pass(self) -> None:
        org = base_org()
        org["lanes"][0]["owns"] = ["src/*.py"]
        org["lanes"][1]["owns"] = ["src/*.css"]
        with tempfile.TemporaryDirectory() as tmp:
            org_path = self._write_json(tmp, "team-org.json", org)
            res = run_cli("validate", str(org_path))
            self.assertEqual(res.returncode, 0, res.stderr)

    def test_check_diff_files_pass_and_integrator(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            org_path = self._write_json(tmp, "team-org.json", base_org())
            res = run_cli(
                "check-diff",
                "--org",
                str(org_path),
                "--lane",
                "lane-a",
                "--files",
                "src/domain_a/model.py",
                "src/domain_a/sub/helper.py",
            )
            self.assertEqual(res.returncode, 0, res.stderr)

            res_int = run_cli(
                "check-diff",
                "--org",
                str(org_path),
                "--lane",
                "integrator",
                "--files",
                "src/index.ts",
                "README.md",
            )
            self.assertEqual(res_int.returncode, 0, res_int.stderr)

    def test_check_diff_out_of_bounds_and_traversal_exit_2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            org_path = self._write_json(tmp, "team-org.json", base_org())
            res = run_cli(
                "check-diff",
                "--org",
                str(org_path),
                "--lane",
                "lane-a",
                "--files",
                "src/domain_a/model.py",
                "src/domain_b/other.py",
            )
            self.assertEqual(res.returncode, 2)
            self.assertIn("src/domain_b/other.py", res.stderr)

            res_trav = run_cli(
                "check-diff",
                "--org",
                str(org_path),
                "--lane",
                "lane-a",
                "--files",
                "src/domain_a/../README.md",
            )
            self.assertEqual(res_trav.returncode, 2)
            self.assertIn("README.md", res_trav.stderr)

    def test_check_diff_forbidden_exits_2(self) -> None:
        org = base_org()
        org["lanes"][0]["forbidden"] = ["src/domain_a/locked.py"]
        with tempfile.TemporaryDirectory() as tmp:
            org_path = self._write_json(tmp, "team-org.json", org)
            res = run_cli(
                "check-diff",
                "--org",
                str(org_path),
                "--lane",
                "lane-a",
                "--files",
                "src/domain_a/locked.py",
            )
            self.assertEqual(res.returncode, 2)
            self.assertIn("forbidden", res.stderr)
            self.assertIn("src/domain_a/locked.py", res.stderr)

    def test_check_diff_with_git_base_catches_untracked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.email", "t@e.st"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
            (repo / "src" / "domain_a").mkdir(parents=True)
            (repo / "src" / "domain_a" / "a.py").write_text("x = 1\n", encoding="utf-8")
            (repo / "README.md").write_text("# hi\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
            base_sha = subprocess.check_output(
                ["git", "rev-parse", "HEAD"], cwd=repo, text=True
            ).strip()

            org_path = self._write_json(tmp, "team-org.json", base_org())
            (repo / "src" / "domain_a" / "a.py").write_text("x = 2\n", encoding="utf-8")
            res_ok = run_cli(
                "check-diff",
                "--org",
                str(org_path),
                "--lane",
                "lane-a",
                "--base",
                base_sha,
                "--cwd",
                str(repo),
            )
            self.assertEqual(res_ok.returncode, 0, res_ok.stderr)

            (repo / "src" / "domain_b").mkdir(parents=True)
            (repo / "src" / "domain_b" / "untracked.py").write_text("y = 1\n", encoding="utf-8")
            res_untracked = run_cli(
                "check-diff",
                "--org",
                str(org_path),
                "--lane",
                "lane-a",
                "--cwd",
                str(repo),
            )
            self.assertEqual(res_untracked.returncode, 2)
            self.assertIn("src/domain_b/untracked.py", res_untracked.stderr)

    def test_check_ledger_3_strike_regressions_and_negative(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ok_ledger = self._write_json(
                tmp,
                "ok.json",
                {
                    "wave_n": 2,
                    "defect_fingerprints": ["lint"],
                    "strike_count": {"lint": 2},
                    "regressions": 1,
                },
            )
            self.assertEqual(run_cli("check-ledger", str(ok_ledger)).returncode, 0)

            strike_ledger = self._write_json(
                tmp,
                "strike.json",
                {"wave_n": 3, "strike_count": {"lint": 3}, "regressions": 0},
            )
            res_strike = run_cli("check-ledger", str(strike_ledger))
            self.assertEqual(res_strike.returncode, 2)
            self.assertIn("strike_count=3", res_strike.stderr)

            reg_ledger = self._write_json(
                tmp,
                "reg.json",
                {"wave_n": 3, "strike_count": {"lint": 1}, "regressions": 2},
            )
            res_reg = run_cli("check-ledger", str(reg_ledger))
            self.assertEqual(res_reg.returncode, 2)
            self.assertIn("regressions=2", res_reg.stderr)

            neg_ledger = self._write_json(
                tmp,
                "neg.json",
                {"wave_n": 1, "strike_count": {"lint": -1}, "regressions": 0},
            )
            self.assertEqual(run_cli("check-ledger", str(neg_ledger)).returncode, 2)


if __name__ == "__main__":
    unittest.main()
