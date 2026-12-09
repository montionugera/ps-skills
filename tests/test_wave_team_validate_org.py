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
            "owns": ["src/index.ts", "package.json", "README.md", ".claude/team-org.json"],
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

    def test_unfilled_flag_rejected_unless_allow_unfilled(self) -> None:
        org = base_org()
        org["unfilled"] = True
        with tempfile.TemporaryDirectory() as tmp:
            org_path = self._write_json(tmp, "team-org.json", org)
            res_fail = run_cli("validate", str(org_path))
            self.assertEqual(res_fail.returncode, 2)
            self.assertIn("unfilled", res_fail.stderr)

            res_ok = run_cli("validate", "--allow-unfilled", str(org_path))
            self.assertEqual(res_ok.returncode, 0, res_ok.stderr)

    def test_missing_integrator_team_org_ownership_exits_2(self) -> None:
        org = base_org()
        org["integrator"]["owns"] = ["src/index.ts", "package.json", "README.md"]
        with tempfile.TemporaryDirectory() as tmp:
            org_path = self._write_json(tmp, "team-org.json", org)
            res = run_cli("validate", str(org_path))
            self.assertEqual(res.returncode, 2)
            self.assertIn(".claude/team-org.json", res.stderr)

    def test_fake_visual_qa_falsifier_rejected_exit_2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            org_fake = base_org()
            org_fake["falsifiers"] = [
                {
                    "id": "visual-check",
                    "kind": "visual-qa",
                    "gate_cmd": "python3 skills/wave-team/scripts/validate_org.py validate .claude/team-org.json",
                    "model_tier": "pro",
                    "veto": True,
                }
            ]
            res_fake = run_cli("validate", str(self._write_json(tmp, "fake.json", org_fake)))
            self.assertEqual(res_fake.returncode, 2)
            self.assertIn("visual-qa", res_fake.stderr)

            org_real = base_org()
            org_real["falsifiers"] = [
                {
                    "id": "visual-check",
                    "kind": "visual-qa",
                    "gate_cmd": "python3 scripts/visual_qa.py --check",
                    "model_tier": "pro",
                    "veto": True,
                }
            ]
            res_real = run_cli("validate", str(self._write_json(tmp, "real.json", org_real)))
            self.assertEqual(res_real.returncode, 0, res_real.stderr)

    def _make_sample_repo(self, root: Path) -> Path:
        repo = root / "repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.email", "t@e.st"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
        (repo / "src" / "domain_a").mkdir(parents=True)
        (repo / "src" / "domain_a" / "app.py").write_text("x = 1\n", encoding="utf-8")
        (repo / "src" / "domain_a" / "test_app.py").write_text("def test_ok(): pass\n", encoding="utf-8")
        (repo / "scripts").mkdir(parents=True)
        (repo / "scripts" / "check.py").write_text("print('ok')\n", encoding="utf-8")
        (repo / "README.md").write_text("# repo\n", encoding="utf-8")
        (repo / ".claude").mkdir(parents=True)
        org = {
            "version": 1,
            "repo": "sample",
            "archetype": "web-app",
            "bypass_threshold": {"max_lines": 250, "max_files": 3},
            "orchestrator": {"role": "chief_of_staff", "edits_code": False},
            "lanes": [
                {
                    "id": "lane-a",
                    "role": "Domain A Specialist",
                    "owns": ["src/domain_a/**"],
                    "forbidden": ["README.md", "scripts/**"],
                    "verify_cmd": "python3 scripts/check.py",
                    "model_tier": "standard",
                }
            ],
            "integrator": {
                "role": "Integrator",
                "owns": ["README.md", "scripts/**", ".claude/team-org.json"],
                "build_cmd": "python3 scripts/check.py",
            },
            "falsifiers": [
                {
                    "id": "code-falsifier",
                    "kind": "script",
                    "gate_cmd": "python3 scripts/check.py",
                    "model_tier": "pro",
                    "veto": True,
                }
            ],
            "known_traps": [],
        }
        (repo / ".claude" / "team-org.json").write_text(json.dumps(org, indent=2), encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
        return repo

    def test_repo_root_valid_and_dead_glob_and_missing_cmd(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._make_sample_repo(Path(tmp))
            org_path = repo / ".claude" / "team-org.json"

            res_ok = run_cli("validate", "--repo-root", str(repo), str(org_path))
            self.assertEqual(res_ok.returncode, 0, res_ok.stderr)
            self.assertEqual(res_ok.stderr, "")

            org_dead = json.loads(org_path.read_text(encoding="utf-8"))
            org_dead["lanes"][0]["owns"].append("nonexistent_dir/**")
            dead_path = self._write_json(tmp, "dead.json", org_dead)
            res_dead = run_cli("validate", "--repo-root", str(repo), str(dead_path))
            self.assertEqual(res_dead.returncode, 2)
            self.assertIn("dead glob", res_dead.stderr)

            org_missing_script = json.loads(org_path.read_text(encoding="utf-8"))
            org_missing_script["falsifiers"][0]["gate_cmd"] = "python3 scripts/does_not_exist.py"
            ms_path = self._write_json(tmp, "ms.json", org_missing_script)
            res_ms = run_cli("validate", "--repo-root", str(repo), str(ms_path))
            self.assertEqual(res_ms.returncode, 2)
            self.assertIn("does_not_exist.py", res_ms.stderr)

            org_missing_bin = json.loads(org_path.read_text(encoding="utf-8"))
            org_missing_bin["integrator"]["build_cmd"] = "definitely_missing_binary_xyz_999 build"
            mb_path = self._write_json(tmp, "mb.json", org_missing_bin)
            res_mb = run_cli("validate", "--repo-root", str(repo), str(mb_path))
            self.assertEqual(res_mb.returncode, 2)
            self.assertIn("definitely_missing_binary_xyz_999", res_mb.stderr)

    def test_repo_root_with_git_ref_uses_ls_tree(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._make_sample_repo(Path(tmp))
            (repo / "src" / "domain_b").mkdir(parents=True)
            (repo / "src" / "domain_b" / "uncommitted.py").write_text("y = 1\n", encoding="utf-8")

            org = json.loads((repo / ".claude" / "team-org.json").read_text(encoding="utf-8"))
            org["lanes"].append(
                {
                    "id": "lane-b",
                    "role": "Domain B",
                    "owns": ["src/domain_b/**"],
                    "forbidden": ["README.md"],
                    "verify_cmd": "python3 scripts/check.py",
                    "model_tier": "flash",
                }
            )
            org_path = self._write_json(tmp, "ref.json", org)

            res_wt = run_cli("validate", "--repo-root", str(repo), str(org_path))
            self.assertEqual(res_wt.returncode, 0, res_wt.stderr)

            res_ref = run_cli("validate", "--repo-root", str(repo), "--ref", "HEAD", str(org_path))
            self.assertEqual(res_ref.returncode, 2)
            self.assertIn("dead glob", res_ref.stderr)

    def test_repo_root_warnings_unowned_and_no_tests_non_fatal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._make_sample_repo(Path(tmp))
            (repo / "src" / "domain_a" / "test_app.py").unlink()
            for i in range(5):
                (repo / f"extra_{i}.txt").write_text("unowned\n", encoding="utf-8")
            subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "unowned files"], cwd=repo, check=True)

            org_path = repo / ".claude" / "team-org.json"
            res = run_cli("validate", "--repo-root", str(repo), str(org_path))
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn("WARN:", res.stderr)
            self.assertIn("unowned (>20%)", res.stderr)
            self.assertIn("has no test files in owns", res.stderr)

    def test_compiled_pattern_matches_dp_semantics_and_scales(self) -> None:
        import fnmatch
        import importlib.util
        import time
        from functools import lru_cache

        spec = importlib.util.spec_from_file_location("validate_org_mod", SCRIPT)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        def dp_ref(path: str, pattern: str) -> bool:
            norm_path = mod.normalize_path(path)
            g_segs = tuple(mod.normalize_pattern(pattern))
            if not norm_path or not g_segs:
                return False
            p_segs = tuple(norm_path)

            @lru_cache(maxsize=None)
            def dp(i: int, j: int) -> bool:
                if i == len(p_segs) and j == len(g_segs):
                    return True
                if j < len(g_segs) and g_segs[j] == "**":
                    return dp(i, j + 1) or (i < len(p_segs) and dp(i + 1, j))
                if i == len(p_segs) or j == len(g_segs):
                    return False
                return fnmatch.fnmatchcase(p_segs[i], g_segs[j]) and dp(i + 1, j + 1)

            return dp(0, 0)

        patterns = [
            "a/b/c.py",
            "a/b/**",
            "a/b/",
            "**/c.py",
            "a/**/c.py",
            "a/**/**/c.py",
            "**",
            "a/*.gd",
            "a/[!x].gd",
            "a/[a-c]?.py",
            "game-client/scripts/battle/**",
            "docs/**/*.md",
            "**/test_*.py",
        ]
        paths = [
            "a/b",
            "a/b/c.py",
            "a/bc/c.py",
            "a/x/y/c.py",
            "c.py",
            "a/foo.gd",
            "a/sub/foo.gd",
            "a/x.gd",
            "a/y.gd",
            "a/a1.py",
            "a/d1.py",
            "game-client/scripts/battle/hero.gd",
            "game-client/scripts/battle_old/hero.gd",
            "docs/spec.md",
            "docs/sub/spec.md",
            "tests/test_app.py",
            "test_root.py",
            "",
            "../escape.py",
        ]
        for pat in patterns:
            for p in paths:
                self.assertEqual(
                    mod.path_matches_pattern(p, pat),
                    dp_ref(p, pat),
                    f"mismatch for path={p!r} pattern={pat!r}",
                )

        # Perf regression guard: 10,000 paths x 120 globs must complete well under 1s.
        fake_files = [f"game-client/assets/zone_{i % 50}/item_{i}.png" for i in range(10_000)]
        fake_globs = [f"game-client/assets/zone_{i}/**" for i in range(50)] + [
            f"game-client/scripts/mod_{i}/**" for i in range(50)
        ] + [f"docs/sub_{i}/**/*.md" for i in range(20)]
        matchers = [mod._compile_pattern(g) for g in fake_globs]
        t0 = time.perf_counter()
        matched = sum(1 for f in fake_files if any(m.match_norm(f) for m in matchers))
        elapsed = time.perf_counter() - t0
        self.assertEqual(matched, 10_000)
        self.assertLess(elapsed, 1.0, f"10k x 120 scan took {elapsed:.3f}s (expected < 1.0s)")


if __name__ == "__main__":
    unittest.main()
