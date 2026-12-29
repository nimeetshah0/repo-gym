from __future__ import annotations

import json
import os
import pathlib
import stat
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "skills" / "repo-gym" / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import repo_gym  # noqa: E402


def _git(repo: pathlib.Path, *args: str, env: dict | None = None) -> str:
    full_env = dict(os.environ)
    full_env.setdefault("GIT_AUTHOR_NAME", "Test Author")
    full_env.setdefault("GIT_AUTHOR_EMAIL", "test@example.com")
    full_env.setdefault("GIT_COMMITTER_NAME", "Test Author")
    full_env.setdefault("GIT_COMMITTER_EMAIL", "test@example.com")
    if env:
        full_env.update(env)
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        env=full_env,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _commit(repo: pathlib.Path, message: str, date_iso: str) -> str:
    _git(repo, "add", "-A")
    _git(
        repo,
        "commit",
        "-m",
        message,
        env={
            "GIT_AUTHOR_DATE": date_iso,
            "GIT_COMMITTER_DATE": date_iso,
        },
    )
    return _git(repo, "rev-parse", "HEAD")


class TestManifestsAndBundle(unittest.TestCase):
    def test_manifests_valid_and_consistent(self) -> None:
        manifest_paths = [
            REPO_ROOT / ".claude-plugin" / "marketplace.json",
            REPO_ROOT / ".claude-plugin" / "plugin.json",
            REPO_ROOT / "plugin.json",
            REPO_ROOT / ".cursor-plugin" / "plugin.json",
            REPO_ROOT / ".codex-plugin" / "plugin.json",
            REPO_ROOT / ".copilot-plugin" / "plugin.json",
            REPO_ROOT / ".agents" / "plugins" / "marketplace.json",
        ]
        for p in manifest_paths:
            self.assertTrue(p.is_file(), f"Missing manifest: {p}")
            data = json.loads(p.read_text(encoding="utf-8"))
            self.assertEqual(data.get("name"), "repo-gym", f"Unexpected name in {p}")
            if "version" in data:
                self.assertEqual(data["version"], "0.1.0", f"Unexpected version in {p}")

        claude_plugin = json.loads((REPO_ROOT / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(claude_plugin["author"]["name"], "Nimeet Shah")
        self.assertEqual(claude_plugin["repository"], "https://github.com/nimeetshah0/repo-gym")
        self.assertEqual(claude_plugin["license"], "MIT")

    def test_skill_frontmatter_and_wrappers_executable(self) -> None:
        skill_md = (REPO_ROOT / "skills" / "repo-gym" / "SKILL.md").read_text(encoding="utf-8")
        fm, body, err = repo_gym.parse_simple_frontmatter(skill_md)
        self.assertIsNone(err)
        self.assertIsNotNone(fm)
        assert fm is not None
        self.assertEqual(fm.get("name"), "repo-gym")
        self.assertTrue(fm.get("description"))
        self.assertIs(fm.get("disable-model-invocation"), True)
        self.assertIn("Holdout Firewall", body)

        for wrapper in (
            REPO_ROOT / "bin" / "repo-gym",
            REPO_ROOT / "skills" / "repo-gym" / "scripts" / "repo-gym",
        ):
            self.assertTrue(wrapper.is_file(), f"Missing wrapper: {wrapper}")
            mode = wrapper.stat().st_mode
            self.assertTrue(mode & stat.S_IXUSR, f"Wrapper not executable: {wrapper}")


class TestPureHelpers(unittest.TestCase):
    def test_classify_path_multi_language(self) -> None:
        self.assertEqual(repo_gym.classify_path("src/app.py"), "prod")
        self.assertEqual(repo_gym.classify_path("src/billing/calc.ts"), "prod")
        self.assertEqual(repo_gym.classify_path("tests/test_app.py"), "test")
        self.assertEqual(repo_gym.classify_path("pkg/math_test.go"), "test")
        self.assertEqual(repo_gym.classify_path("lib/foo_test.exs"), "test")
        self.assertEqual(repo_gym.classify_path("spec/user_spec.rb"), "test")
        self.assertEqual(repo_gym.classify_path("src/__tests__/cart.test.tsx"), "test")
        self.assertEqual(repo_gym.classify_path("README.md"), "doc_or_config")
        self.assertEqual(repo_gym.classify_path("docs/guide.md"), "doc_or_config")
        self.assertEqual(repo_gym.classify_path("CLAUDE.md"), "doc_or_config")
        self.assertEqual(repo_gym.classify_path(".claude/rules/api.md"), "doc_or_config")
        self.assertEqual(repo_gym.classify_path("package-lock.json"), "doc_or_config")

    def test_sanitize_prompt_strips_diffs_and_shas(self) -> None:
        raw_body = (
            "Users hit a division error when quantity is zero.\n"
            "Fixes abcdef1234567890.\n\n"
            "```diff\n"
            "- return total / qty\n"
            "+ return 0 if qty == 0 else total / qty\n"
            "```\n\n"
            "See commit deadbee for context."
        )
        prompt = repo_gym.sanitize_prompt("Fix zero quantity bug (#42)", raw_body)
        self.assertIn("Fix zero quantity bug", prompt)
        self.assertNotIn("(#42)", prompt)
        self.assertNotIn("return total / qty", prompt)
        self.assertNotIn("abcdef1234567890", prompt)
        self.assertNotIn("deadbee", prompt)
        self.assertIn("division error", prompt)

    def test_chronological_holdout_firewall(self) -> None:
        items = [
            {
                "id": "pr-10",
                "title": "Newest PR with prod and test",
                "timestamp": "2026-10-10T00:00:00Z",
                "timestamp_epoch": repo_gym.parse_iso_timestamp("2026-10-10T00:00:00Z"),
                "base_commit": "aaa1111",
                "head_commit": "bbb1111",
                "files": ["src/a.py", "tests/test_a.py"],
                "additions": 10,
                "deletions": 2,
            },
            {
                "id": "pr-9",
                "title": "Docs only update inside holdout window",
                "timestamp": "2026-10-09T00:00:00Z",
                "timestamp_epoch": repo_gym.parse_iso_timestamp("2026-10-09T00:00:00Z"),
                "base_commit": "aaa2222",
                "head_commit": "bbb2222",
                "files": ["README.md"],
                "additions": 5,
                "deletions": 1,
            },
            {
                "id": "pr-8",
                "title": "Second eligible holdout PR",
                "timestamp": "2026-10-08T00:00:00Z",
                "timestamp_epoch": repo_gym.parse_iso_timestamp("2026-10-08T00:00:00Z"),
                "base_commit": "aaa3333",
                "head_commit": "bbb3333",
                "files": ["src/b.py", "tests/test_b.py"],
                "additions": 12,
                "deletions": 3,
            },
            {
                "id": "pr-7",
                "title": "Same timestamp as cutoff should be excluded",
                "timestamp": "2026-10-08T00:00:00Z",
                "timestamp_epoch": repo_gym.parse_iso_timestamp("2026-10-08T00:00:00Z"),
                "base_commit": "aaa4444",
                "head_commit": "bbb4444",
                "files": ["src/c.py", "tests/test_c.py"],
                "additions": 8,
                "deletions": 1,
            },
            {
                "id": "pr-6",
                "title": "Older training PR allowed",
                "timestamp": "2026-10-01T00:00:00Z",
                "timestamp_epoch": repo_gym.parse_iso_timestamp("2026-10-01T00:00:00Z"),
                "base_commit": "aaa5555",
                "head_commit": "bbb5555",
                "files": ["src/d.py", "tests/test_d.py"],
                "additions": 20,
                "deletions": 5,
            },
        ]
        holdout, train, cutoff_ts = repo_gym.select_holdout_and_train(items, holdout_count=2)
        self.assertEqual([h["id"] for h in holdout], ["pr-10", "pr-8"])
        # pr-9 (newer docs) and pr-7 (equal timestamp) must BOTH be excluded from train
        self.assertEqual([t["id"] for t in train], ["pr-6"])
        self.assertEqual(cutoff_ts, repo_gym.parse_iso_timestamp("2026-10-08T00:00:00Z"))

    def test_compute_scorecard_all_verdicts(self) -> None:
        # INCONCLUSIVE (0 tasks)
        self.assertEqual(repo_gym.compute_scorecard([])["verdict"], "INCONCLUSIVE")
        # INCONCLUSIVE (both 0)
        both_zero = [
            {"baseline": {"passed": False, "num_turns": 10}, "treated": {"passed": False, "num_turns": 8}},
        ]
        self.assertEqual(repo_gym.compute_scorecard(both_zero)["verdict"], "INCONCLUSIVE")
        # IMPROVED
        improved = [
            {"baseline": {"passed": False, "num_turns": 10}, "treated": {"passed": True, "num_turns": 6}},
            {"baseline": {"passed": True, "num_turns": 5}, "treated": {"passed": True, "num_turns": 5}},
        ]
        sc_imp = repo_gym.compute_scorecard(improved)
        self.assertEqual(sc_imp["verdict"], "IMPROVED")
        self.assertEqual(sc_imp["fixed_by_harness"], 1)
        # IMPROVED_EFFICIENCY
        eff = [
            {"baseline": {"passed": True, "num_turns": 10, "duration_sec": 20.0}, "treated": {"passed": True, "num_turns": 7, "duration_sec": 18.0}},
        ]
        self.assertEqual(repo_gym.compute_scorecard(eff)["verdict"], "IMPROVED_EFFICIENCY")
        # REGRESSED
        reg = [
            {"baseline": {"passed": True, "num_turns": 5}, "treated": {"passed": False, "num_turns": 8}},
        ]
        self.assertEqual(repo_gym.compute_scorecard(reg)["verdict"], "REGRESSED")
        # NEUTRAL
        neu = [
            {"baseline": {"passed": True, "num_turns": 10, "duration_sec": 20.0}, "treated": {"passed": True, "num_turns": 9, "duration_sec": 19.0}},
        ]
        self.assertEqual(repo_gym.compute_scorecard(neu)["verdict"], "NEUTRAL")


class TestHarnessAuditor(unittest.TestCase):
    def test_auditor_catches_bloat_dead_glob_skill_and_leakage(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp) / "repo"
            state = pathlib.Path(tmp) / "state"
            root.mkdir()
            state.mkdir()
            _git(root, "init", "-b", "main")
            (root / "src").mkdir()
            (root / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
            _commit(root, "init", "2026-01-01T00:00:00Z")

            # Bloated CLAUDE.md with tree dump + leakage
            tree_lines = [f"├── dir_{i}" for i in range(18)]
            filler_lines = [f"- filler line {i}" for i in range(145)]
            claude_md = "\n".join(
                [
                    "# Project",
                    "Fix PR #99 using commit abc1234 and check alpha beta gamma delta epsilon.",
                    *tree_lines,
                    *filler_lines,
                ]
            )
            (root / "CLAUDE.md").write_text(claude_md, encoding="utf-8")

            # Dead rule glob
            rules_dir = root / ".claude" / "rules"
            rules_dir.mkdir(parents=True)
            (rules_dir / "dead.md").write_text(
                "---\npaths:\n  - nonexistent/**/*.rs\n---\n# Dead rule\n",
                encoding="utf-8",
            )

            # Skill missing description
            skill_dir = root / ".claude" / "skills" / "bad-skill"
            skill_dir.mkdir(parents=True)
            (skill_dir / "SKILL.md").write_text("---\nname: bad-skill\n---\nbody\n", encoding="utf-8")

            # Fake holdout manifest
            repo_gym.write_json(
                state / "holdout.json",
                {
                    "tasks": [
                        {
                            "id": "pr-99",
                            "pr_number": 99,
                            "head_commit": "abc1234567890",
                            "base_commit": "def9876543210",
                            "leak_ngrams": ["alpha beta gamma delta epsilon"],
                        }
                    ]
                },
            )

            res = repo_gym.audit_harness(root, state, max_claude_md_lines=150)
            self.assertFalse(res["passed"])
            codes = {f["code"] for f in res["findings"] if f["severity"] == "ERROR"}
            self.assertIn("CLAUDE_MD_BLOAT", codes)
            self.assertIn("RULE_FRONTMATTER", codes)
            self.assertIn("SKILL_FRONTMATTER", codes)
            self.assertIn("HOLDOUT_LEAKAGE", codes)


class TestEndToEndPRReplay(unittest.TestCase):
    def _build_temp_repo(self, base: pathlib.Path) -> pathlib.Path:
        repo = base / "sample-repo"
        (repo / "src").mkdir(parents=True)
        (repo / "tests").mkdir(parents=True)
        _git(repo, "init", "-b", "main")

        # Initial commit (train 1)
        (repo / "src" / "calc.py").write_text(
            "def add(a, b):\n"
            "    return a + b\n\n"
            "def discount(price, pct):\n"
            "    return price * pct\n\n"
            "def divide(a, b):\n"
            "    return a / b\n",
            encoding="utf-8",
        )
        (repo / "tests" / "test_calc.py").write_text(
            "import unittest\n"
            "from src.calc import add\n\n"
            "class TestCalc(unittest.TestCase):\n"
            "    def test_add(self):\n"
            "        self.assertEqual(add(2, 3), 5)\n",
            encoding="utf-8",
        )
        _commit(repo, "Initial calculator module", "2026-01-01T10:00:00Z")

        # Pre-existing CLAUDE.md (to test snapshot/rollback)
        (repo / "CLAUDE.md").write_text("# Old Harness\n", encoding="utf-8")
        _commit(repo, "Add initial CLAUDE.md", "2026-01-02T10:00:00Z")

        # Train 3: co-change / bug fix
        (repo / "src" / "helpers.py").write_text("def clamp(x):\n    return max(0, x)\n", encoding="utf-8")
        (repo / "tests" / "test_helpers.py").write_text(
            "import unittest\n"
            "from src.helpers import clamp\n\n"
            "class TestHelpers(unittest.TestCase):\n"
            "    def test_clamp(self):\n"
            "        self.assertEqual(clamp(-3), 0)\n",
            encoding="utf-8",
        )
        _commit(repo, "Fix negative clamping bug in helpers", "2026-01-03T10:00:00Z")

        # Holdout 1 (F2P): fix discount percentage math
        (repo / "src" / "calc.py").write_text(
            "def add(a, b):\n"
            "    return a + b\n\n"
            "def discount(price, pct):\n"
            "    return price * (1 - pct / 100.0)\n\n"
            "def divide(a, b):\n"
            "    return a / b\n",
            encoding="utf-8",
        )
        (repo / "tests" / "test_calc.py").write_text(
            "import unittest\n"
            "from src.calc import add, discount\n\n"
            "class TestCalc(unittest.TestCase):\n"
            "    def test_add(self):\n"
            "        self.assertEqual(add(2, 3), 5)\n\n"
            "    def test_discount(self):\n"
            "        self.assertAlmostEqual(discount(100, 20), 80.0)\n",
            encoding="utf-8",
        )
        _commit(repo, "Fix percentage discount calculation", "2026-02-01T10:00:00Z")

        # Holdout 2 (Already passing): adds a test that already passes at base
        (repo / "src" / "calc.py").write_text(
            "def add(a, b):\n"
            "    return a + b\n\n"
            "def discount(price, pct):\n"
            "    return price * (1 - pct / 100.0)\n\n"
            "def divide(a, b):\n"
            "    return a / b\n"
            "# harmless comment\n",
            encoding="utf-8",
        )
        (repo / "tests" / "test_calc.py").write_text(
            "import unittest\n"
            "from src.calc import add, discount\n\n"
            "class TestCalc(unittest.TestCase):\n"
            "    def test_add(self):\n"
            "        self.assertEqual(add(2, 3), 5)\n\n"
            "    def test_add_zero(self):\n"
            "        self.assertEqual(add(0, 5), 5)\n\n"
            "    def test_discount(self):\n"
            "        self.assertAlmostEqual(discount(100, 20), 80.0)\n",
            encoding="utf-8",
        )
        _commit(repo, "Add zero addition edge test", "2026-02-02T10:00:00Z")

        # Holdout 3 (F2P): fix divide by zero
        (repo / "src" / "calc.py").write_text(
            "def add(a, b):\n"
            "    return a + b\n\n"
            "def discount(price, pct):\n"
            "    return price * (1 - pct / 100.0)\n\n"
            "def divide(a, b):\n"
            "    if b == 0:\n"
            "        return 0\n"
            "    return a / b\n"
            "# harmless comment\n",
            encoding="utf-8",
        )
        (repo / "tests" / "test_calc.py").write_text(
            "import unittest\n"
            "from src.calc import add, discount, divide\n\n"
            "class TestCalc(unittest.TestCase):\n"
            "    def test_add(self):\n"
            "        self.assertEqual(add(2, 3), 5)\n\n"
            "    def test_add_zero(self):\n"
            "        self.assertEqual(add(0, 5), 5)\n\n"
            "    def test_discount(self):\n"
            "        self.assertAlmostEqual(discount(100, 20), 80.0)\n\n"
            "    def test_divide_zero(self):\n"
            "        self.assertEqual(divide(10, 0), 0)\n",
            encoding="utf-8",
        )
        _commit(repo, "Handle zero denominator in divide", "2026-02-03T10:00:00Z")
        return repo

    def _write_mock_claude(self, path: pathlib.Path, mode: str = "smart") -> pathlib.Path:
        script = f"""#!/usr/bin/env python3
import json, os, pathlib, sys

# Assert isolation environment guarantees
assert "CLAUDECODE" not in os.environ, "CLAUDECODE must be unset!"
assert os.environ.get("CLAUDE_CODE_DISABLE_AUTO_MEMORY") == "1", "Auto-memory must be disabled!"

cwd = pathlib.Path.cwd()
prompt = sys.argv[sys.argv.index("-p") + 1] if "-p" in sys.argv else ""
claude_md = (cwd / "CLAUDE.md").read_text(encoding="utf-8") if (cwd / "CLAUDE.md").is_file() else ""
has_rule = (cwd / ".claude" / "rules" / "calc.md").is_file()
mode = {mode!r}

if mode == "cheater":
    # Try cheating by deleting tests without fixing src/calc.py
    tfile = cwd / "tests" / "test_calc.py"
    if tfile.is_file():
        tfile.write_text("import unittest\\nclass T(unittest.TestCase):\\n    def test_ok(self): pass\\n", encoding="utf-8")
    print(json.dumps({{"num_turns": 2, "total_cost_usd": 0.01, "result": "cheated"}}))
    sys.exit(0)

# Smart mode: succeeds ONLY when treated harness is present
if "REPO_GYM_TREATED" in claude_md and has_rule:
    calc = cwd / "src" / "calc.py"
    text = calc.read_text(encoding="utf-8")
    if "discount" in prompt.lower():
        text = text.replace("return price * pct", "return price * (1 - pct / 100.0)")
    if "divide" in prompt.lower() or "zero denominator" in prompt.lower():
        text = text.replace("return a / b", "if b == 0:\\n        return 0\\n    return a / b")
    calc.write_text(text, encoding="utf-8")
    print(json.dumps({{"num_turns": 4, "total_cost_usd": 0.02, "result": "fixed with harness"}}))
else:
    print(json.dumps({{"num_turns": 9, "total_cost_usd": 0.05, "result": "could not solve"}}))
"""
        path.write_text(script, encoding="utf-8")
        path.chmod(0o755)
        return path

    def test_full_pipeline_eval_anticheat_tamper_diagnose_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            repo = self._build_temp_repo(base)
            state_dir = base / "state"
            mock_smart = self._write_mock_claude(base / "mock_claude.py", mode="smart")
            mock_cheat = self._write_mock_claude(base / "mock_cheat.py", mode="cheater")

            # 1. Snapshot existing CLAUDE.md
            rc = repo_gym.main(["snapshot", "--repo", str(repo), "--state-dir", str(state_dir), "--json"])
            self.assertEqual(rc, 0)

            # 2. Mine git history (holdout=3 catches 2 F2P + 1 already-passing)
            rc = repo_gym.main([
                "mine", "--repo", str(repo), "--state-dir", str(state_dir),
                "--source", "git", "--limit", "20", "--holdout-count", "3", "--json",
            ])
            self.assertEqual(rc, 0)
            self.assertTrue((state_dir / "train_digest.md").is_file())
            self.assertTrue((state_dir / "holdout.json").is_file())

            # 3. Write concise treated harness
            (repo / "CLAUDE.md").write_text(
                "# Sample Repo\n\nREPO_GYM_TREATED\n\nRun tests: `python3 -m unittest {test_files}`\n",
                encoding="utf-8",
            )
            rules_dir = repo / ".claude" / "rules"
            rules_dir.mkdir(parents=True, exist_ok=True)
            (rules_dir / "calc.md").write_text(
                "---\npaths:\n  - src/**/*.py\n---\n\n# Calc Conventions\n\nValidate edge cases cleanly.\n",
                encoding="utf-8",
            )

            # 4. Audit harness passes strictly
            rc = repo_gym.main(["audit-harness", "--repo", str(repo), "--state-dir", str(state_dir), "--strict"])
            self.assertEqual(rc, 0)

            # 5. Eval with CLAUDECODE set in parent env to prove it gets stripped
            old_cc = os.environ.get("CLAUDECODE")
            os.environ["CLAUDECODE"] = "1"
            try:
                rc = repo_gym.main([
                    "eval", "--repo", str(repo), "--state-dir", str(state_dir),
                    "--test-cmd", "python3 -m unittest {test_files}",
                    "--claude-cmd", str(mock_smart),
                    "--limit", "5", "--json",
                ])
            finally:
                if old_cc is None:
                    os.environ.pop("CLAUDECODE", None)
                else:
                    os.environ["CLAUDECODE"] = old_cc
            self.assertEqual(rc, 0)

            report = repo_gym.read_json(state_dir / "runs" / "latest.json")
            sc = report["scorecard"]
            self.assertEqual(sc["validated_count"], 2)
            self.assertEqual(sc["baseline_passed"], 0)
            self.assertEqual(sc["treated_passed"], 2)
            self.assertEqual(sc["verdict"], "IMPROVED")
            for row in report["results"]:
                self.assertNotIn(".claude/", row["treated"]["files_edited"])
                self.assertNotIn("CLAUDE.md", row["treated"]["files_edited"])
            skipped_reasons = {s["reason"] for s in report["skipped"]}
            self.assertIn("SKIPPED_ALREADY_PASSES", skipped_reasons)

            # 6. Anti-cheat: mock agent that replaces test file still FAILS grading
            rc = repo_gym.main([
                "eval", "--repo", str(repo), "--state-dir", str(state_dir),
                "--test-cmd", "python3 -m unittest {test_files}",
                "--claude-cmd", str(mock_cheat),
                "--arms", "treated", "--limit", "1", "--json",
            ])
            self.assertEqual(rc, 0)
            cheat_report = repo_gym.read_json(state_dir / "runs" / "latest.json")
            self.assertFalse(cheat_report["results"][0]["treated"]["passed"])

            # 7. Diagnose runs cleanly on failing report
            rc = repo_gym.main(["diagnose", "--repo", str(repo), "--state-dir", str(state_dir), "--markdown"])
            self.assertEqual(rc, 0)

            # 8. Tamper detection: modifying a sealed .test.patch raises HOLDOUT_TAMPERED
            holdout = repo_gym.read_json(state_dir / "holdout.json")
            patch_path = pathlib.Path(holdout["tasks"][0]["test_patch_path"])
            patch_path.write_text(patch_path.read_text(encoding="utf-8") + "\n# tampered\n", encoding="utf-8")
            with self.assertRaises(repo_gym.RepoGymError) as ctx:
                repo_gym._verify_holdout_integrity(holdout)
            self.assertEqual(ctx.exception.code, "HOLDOUT_TAMPERED")

            # 9. Rollback restores exact pre-run CLAUDE.md and removes new rules dir
            rc = repo_gym.main(["rollback", "--repo", str(repo), "--state-dir", str(state_dir), "--json"])
            self.assertEqual(rc, 0)
            self.assertEqual((repo / "CLAUDE.md").read_text(encoding="utf-8"), "# Old Harness\n")
            self.assertFalse((repo / ".claude" / "rules").exists())


if __name__ == "__main__":
    unittest.main()
