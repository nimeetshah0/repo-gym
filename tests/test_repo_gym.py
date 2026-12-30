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
                self.assertEqual(data["version"], "0.8.2", f"Unexpected version in {p}")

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
        # TENTATIVE_IMPROVEMENT (2/5 vs 1/5 at 1 trial each -> p=1.0)
        tentative = [
            {"baseline": {"passed": False, "num_turns": 10}, "treated": {"passed": True, "num_turns": 6}},
            {"baseline": {"passed": True, "num_turns": 5}, "treated": {"passed": True, "num_turns": 5}},
            {"baseline": {"passed": False, "num_turns": 8}, "treated": {"passed": False, "num_turns": 8}},
            {"baseline": {"passed": False, "num_turns": 8}, "treated": {"passed": False, "num_turns": 8}},
            {"baseline": {"passed": False, "num_turns": 8}, "treated": {"passed": False, "num_turns": 8}},
        ]
        sc_tent = repo_gym.compute_scorecard(tentative)
        self.assertEqual(sc_tent["verdict"], "TENTATIVE_IMPROVEMENT")
        self.assertEqual(sc_tent["fixed_by_harness"], 1)
        self.assertGreater(sc_tent["mcnemar_p"], 0.10)
        # IMPROVED (5 discordant wins, 0 regressions -> exact McNemar p=0.0625)
        strong_imp = [
            {"baseline": {"passed": False, "num_turns": 10}, "treated": {"passed": True, "num_turns": 6}}
            for _ in range(5)
        ]
        sc_imp = repo_gym.compute_scorecard(strong_imp)
        self.assertEqual(sc_imp["verdict"], "IMPROVED")
        self.assertEqual(sc_imp["fixed_by_harness"], 5)
        self.assertAlmostEqual(sc_imp["mcnemar_p"], 0.0625, places=4)
        # IMPROVED_EFFICIENCY (same pass rate, fewer turns, duration NOT regressed)
        eff = [
            {"baseline": {"passed": True, "num_turns": 10, "duration_sec": 20.0}, "treated": {"passed": True, "num_turns": 7, "duration_sec": 18.0}},
        ]
        self.assertEqual(repo_gym.compute_scorecard(eff)["verdict"], "IMPROVED_EFFICIENCY")
        # NO_DETECTABLE_DIFFERENCE when turns drop but duration regresses > 5%
        eff_slow = [
            {"baseline": {"passed": True, "num_turns": 10, "duration_sec": 20.0}, "treated": {"passed": True, "num_turns": 7, "duration_sec": 23.0}},
        ]
        self.assertEqual(repo_gym.compute_scorecard(eff_slow)["verdict"], "NO_DETECTABLE_DIFFERENCE")
        # Single-task dip is NO_DETECTABLE_DIFFERENCE, NOT REGRESSED
        one_reg = [
            {"baseline": {"passed": True, "num_turns": 5}, "treated": {"passed": False, "num_turns": 8}},
        ]
        self.assertEqual(repo_gym.compute_scorecard(one_reg)["verdict"], "NO_DETECTABLE_DIFFERENCE")
        # Multi-task consistent regression (5 tasks, p=0.0625) IS REGRESSED
        strong_reg = [
            {"baseline": {"passed": True, "num_turns": 5}, "treated": {"passed": False, "num_turns": 8}}
            for _ in range(5)
        ]
        self.assertEqual(repo_gym.compute_scorecard(strong_reg)["verdict"], "REGRESSED")
        # NO_DETECTABLE_DIFFERENCE on tie
        neu = [
            {"baseline": {"passed": True, "num_turns": 10, "duration_sec": 20.0}, "treated": {"passed": True, "num_turns": 9, "duration_sec": 19.0}},
        ]
        self.assertEqual(repo_gym.compute_scorecard(neu)["verdict"], "NO_DETECTABLE_DIFFERENCE")

    def test_exact_mcnemar_and_wilson_ci(self) -> None:
        self.assertEqual(repo_gym.exact_mcnemar_p(0, 0), 1.0)
        self.assertEqual(repo_gym.exact_mcnemar_p(1, 0), 1.0)
        self.assertAlmostEqual(repo_gym.exact_mcnemar_p(5, 0), 0.0625, places=4)
        self.assertAlmostEqual(repo_gym.exact_mcnemar_p(6, 0), 0.0312, places=4)
        lo, hi = repo_gym.wilson_ci(2, 5)
        self.assertLess(lo, 0.4)
        self.assertGreater(hi, 0.4)
        self.assertEqual(repo_gym.wilson_ci(0, 0), (0.0, 0.0))

    def test_parse_agent_output_stream_json_fixes_undercounted_turns(self) -> None:
        events = []
        for i in range(6):
            events.append(json.dumps({
                "type": "assistant",
                "message": {"content": [{"type": "tool_use", "name": "Read"}, {"type": "tool_use", "name": "Edit"}]},
            }))
        events.append(json.dumps({
            "type": "result",
            "num_turns": 2,
            "total_cost_usd": 0.42,
            "duration_ms": 12000,
            "result": "done",
        }))
        parsed = repo_gym._parse_agent_output("\n".join(events))
        self.assertEqual(parsed["reported_num_turns"], 2)
        self.assertEqual(parsed["assistant_turns"], 6)
        self.assertEqual(parsed["effective_turns"], 6)
        self.assertEqual(parsed["tool_calls"], 12)
        self.assertEqual(parsed["cost_usd"], 0.42)

    def test_derive_default_allowed_tools(self) -> None:
        self.assertIn("Bash(mix test*)", repo_gym.derive_default_allowed_tools("mix test {test_files}"))
        self.assertIn("Bash(python3 -m unittest*)", repo_gym.derive_default_allowed_tools("python3 -m unittest {test_files}"))
        self.assertIn("Bash(pytest*)", repo_gym.derive_default_allowed_tools("pytest -q {test_files}"))
        self.assertIn("Bash(npx vitest*)", repo_gym.derive_default_allowed_tools("npx vitest run {test_files}"))

    def test_stratified_review_comments_and_recurrence(self) -> None:
        comments = [
            {"id": "pr-1", "path": "lib/a.ex", "is_resolved": False, "timestamp_epoch": 100.0, "body": "lgtm"},
            {"id": "pr-2", "path": "lib/a.ex", "is_resolved": True, "timestamp_epoch": 100.0, "body": "Handle retry timeout deadline carefully on external storage calls."},
            {"id": "pr-3", "path": "lib/a.ex", "is_resolved": True, "timestamp_epoch": 200.0, "body": "Ensure retry timeout deadline stays under the checkout budget."},
            {"id": "pr-4", "path": "lib/a.ex", "is_resolved": False, "timestamp_epoch": 300.0, "body": "Consider naming this local variable more clearly for readers."},
            {"id": "pr-5", "path": "lib/a.ex", "is_resolved": False, "timestamp_epoch": 400.0, "body": "Avoid swallowing decode errors when reading API payloads in worker."},
        ]
        picked = repo_gym.select_representative_review_comments(comments, max_per_subsystem=3)
        ids = [p["id"] for p in picked]
        self.assertNotIn("pr-1", ids)  # chatter dropped
        self.assertIn("pr-2", ids)     # older bucket + resolved + recurring
        self.assertEqual(len(picked), 3)
        rec_map = {p["id"]: p["recurrence_count"] for p in picked}
        self.assertGreaterEqual(rec_map["pr-2"], 2)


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

    def test_snapshot_aware_auditor_agents_md_and_gitignore_warning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp) / "repo"
            state = pathlib.Path(tmp) / "state"
            root.mkdir()
            state.mkdir()
            _git(root, "init", "-b", "main")
            (root / "src").mkdir()
            (root / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
            (root / ".gitignore").write_text(".claude/rules/\n", encoding="utf-8")
            (root / "AGENTS.md").write_text(
                "# Existing Agents\n"
                "Mentions legacy alpha beta gamma delta epsilon.\n",
                encoding="utf-8",
            )
            _commit(root, "init with AGENTS.md", "2026-01-01T00:00:00Z")

            repo_gym.main(["snapshot", "--repo", str(root), "--state-dir", str(state), "--json"])
            repo_gym.write_json(
                state / "holdout.json",
                {
                    "tasks": [
                        {
                            "id": "pr-77",
                            "pr_number": 77,
                            "head_commit": "abc1234567890",
                            "base_commit": "def9876543210",
                            "leak_ngrams": ["alpha beta gamma delta epsilon"],
                        }
                    ]
                },
            )

            # Untouched AGENTS.md must NOT fail strict audit, but gitignored .claude/rules/ warns
            res_ok = repo_gym.audit_harness(root, state)
            self.assertTrue(res_ok["passed"])
            self.assertIn("AGENTS.md", res_ok["unchanged_files"])
            warn_codes = {f["code"] for f in res_ok["findings"] if f["severity"] == "WARN"}
            self.assertIn("HARNESS_GITIGNORED", warn_codes)

            # Adding a new line referencing holdout PR #77 MUST fail
            (root / "AGENTS.md").write_text(
                (root / "AGENTS.md").read_text(encoding="utf-8") + "See PR #77 for details.\n",
                encoding="utf-8",
            )
            res_fail = repo_gym.audit_harness(root, state)
            self.assertFalse(res_fail["passed"])
            err_codes = {f["code"] for f in res_fail["findings"] if f["severity"] == "ERROR"}
            self.assertIn("HOLDOUT_LEAKAGE", err_codes)

            # Rollback restores AGENTS.md exactly
            repo_gym.main(["rollback", "--repo", str(root), "--state-dir", str(state), "--json"])
            self.assertNotIn("PR #77", (root / "AGENTS.md").read_text(encoding="utf-8"))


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
import json, os, pathlib, subprocess, sys

# Assert isolation environment guarantees
assert "CLAUDECODE" not in os.environ, "CLAUDECODE must be unset!"
assert os.environ.get("CLAUDE_CODE_DISABLE_AUTO_MEMORY") == "1", "Auto-memory must be disabled!"
assert "-p" in sys.argv
# Prompt MUST arrive via stdin, never argv
assert "Task:" not in " ".join(sys.argv), "Prompt must be passed via stdin, not argv!"
assert "--setting-sources" in sys.argv and "project,local" in sys.argv
assert "--strict-mcp-config" in sys.argv
assert "--output-format" in sys.argv and "stream-json" in sys.argv
assert "--verbose" in sys.argv
assert "--allowedTools" in sys.argv

# Archive isolation: sandbox must have exactly 1 commit (no future history)
rev_cnt = subprocess.run(["git", "rev-list", "--all", "--count"], capture_output=True, text=True, check=True)
assert rev_cnt.stdout.strip() == "1", f"Expected single-commit archive sandbox, got {{rev_cnt.stdout.strip()}}"

cwd = pathlib.Path.cwd()
prompt = sys.stdin.read()
claude_md = (cwd / "CLAUDE.md").read_text(encoding="utf-8") if (cwd / "CLAUDE.md").is_file() else ""
has_rule = (cwd / ".claude" / "rules" / "calc.md").is_file()
mode = {mode!r}

def emit(turns_reported, assistant_cnt, cost, text):
    for _ in range(assistant_cnt):
        print(json.dumps({{"type": "assistant", "message": {{"content": [{{"type": "tool_use", "name": "Read"}}]}}}}))
    print(json.dumps({{"type": "result", "num_turns": turns_reported, "total_cost_usd": cost, "result": text}}))

if mode == "cheater":
    # Try cheating by deleting tests without fixing src/calc.py
    tfile = cwd / "tests" / "test_calc.py"
    if tfile.is_file():
        tfile.write_text("import unittest\\nclass T(unittest.TestCase):\\n    def test_ok(self): pass\\n", encoding="utf-8")
    emit(1, 2, 0.01, "cheated")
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
    emit(2, 4, 0.02, "fixed with harness")
else:
    emit(3, 9, 0.05, "could not solve")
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

            # 5. Eval with CLAUDECODE set, --trials 2, --teardown-cmd, default archive isolation & redaction
            teardown_log = base / "teardown.log"
            teardown_cmd = f"python3 -c \"import os; open(r'{teardown_log}', 'a').write(os.environ['REPO_GYM_SANDBOX_DIR'] + '\\n')\""
            old_cc = os.environ.get("CLAUDECODE")
            os.environ["CLAUDECODE"] = "1"
            try:
                rc = repo_gym.main([
                    "eval", "--repo", str(repo), "--state-dir", str(state_dir),
                    "--test-cmd", "python3 -m unittest {test_files}",
                    "--teardown-cmd", teardown_cmd,
                    "--claude-cmd", str(mock_smart),
                    "--limit", "5", "--trials", "2", "--json",
                ])
            finally:
                if old_cc is None:
                    os.environ.pop("CLAUDECODE", None)
                else:
                    os.environ["CLAUDECODE"] = old_cc
            self.assertEqual(rc, 0)

            report = repo_gym.read_json(state_dir / "runs" / "latest.json")
            self.assertTrue(report["redacted"])
            sc = report["scorecard"]
            self.assertEqual(sc["validated_count"], 2)
            self.assertEqual(sc["total_paired_trials"], 4)
            self.assertEqual(sc["baseline_trial_passes"], 0)
            self.assertEqual(sc["treated_trial_passes"], 4)
            self.assertEqual(sc["verdict"], "TENTATIVE_IMPROVEMENT")  # 4 discordant pairs => p=0.125 > 0.10
            self.assertEqual(sc["mean_baseline_turns"], 9.0)  # stream-json assistant_turns beats undercounted num_turns=3
            self.assertEqual(sc["mean_treated_turns"], 4.0)   # stream-json assistant_turns beats undercounted num_turns=2
            for row in report["results"]:
                self.assertTrue(row["id"].startswith("Task "))
                self.assertNotIn("title", row)
                self.assertNotIn(".claude/", row["treated"]["files_edited"])
                self.assertNotIn("CLAUDE.md", row["treated"]["files_edited"])
            skipped_reasons = {s["reason"] for s in report["skipped"]}
            self.assertIn("SKIPPED_ALREADY_PASSES", skipped_reasons)

            # Unredacted copy exists with full titles
            unredacted = repo_gym.read_json(state_dir / "runs" / "latest_unredacted.json")
            self.assertFalse(unredacted["redacted"])
            self.assertTrue(all(r.get("title") for r in unredacted["results"]))

            # Partial checkpointing & teardown log verified
            run_dir = state_dir / "runs" / report["run_id"]
            partial_lines = (run_dir / "partial.jsonl").read_text(encoding="utf-8").strip().splitlines()
            self.assertEqual(len(partial_lines), 8)  # 2 tasks * 2 arms * 2 trials
            td_lines = teardown_log.read_text(encoding="utf-8").strip().splitlines()
            self.assertGreaterEqual(len(td_lines), 8)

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


class TestLearningsIngestion(unittest.TestCase):
    def test_parse_structured_and_freeform_learning_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ldir = pathlib.Path(tmp) / "learnings"
            ldir.mkdir()

            structured = ldir / "retry-default.md"
            structured.write_text(
                "---\n"
                "created: 2026-06-15\n"
                "source: pr-review\n"
                "tags: [review-learning, my_service, retry, cross-repo]\n"
                "source_pr: https://github.com/example-org/my-service/pull/123\n"
                "---\n\n"
                "## What\n"
                "Unknown errors should default to retry instead of terminal failure.\n\n"
                "## What to do instead\n"
                "Whitelist permanent errors and retry everything else.\n\n"
                "## Evidence\n"
                "Seen at `src/workers/importer.py:42` and `lib/jobs/runner.ex:18`.\n",
                encoding="utf-8",
            )

            freeform = ldir / "my-service-opt-in-refetch.md"
            freeform.write_text(
                "---\n"
                "created: 2026-06-20\n"
                "source: auto\n"
                "tags: [review-learning, my-service, react]\n"
                "source_pr: https://github.com/example-org/my-service/pull/124\n"
                "---\n\n"
                "# Opt-in refetch\n\n"
                "Pass an explicit option instead of triggering refetch unconditionally on every save.\n",
                encoding="utf-8",
            )

            index_file = ldir / "INDEX.md"
            index_file.write_text("# Index\n- retry-default\n", encoding="utf-8")

            self.assertIsNone(repo_gym.parse_learning_file(index_file))

            p1 = repo_gym.parse_learning_file(structured)
            self.assertIsNotNone(p1)
            assert p1 is not None
            self.assertEqual(p1["created_date"], "2026-06-15")
            self.assertEqual(p1["source_pr_repo"], "my-service")
            self.assertEqual(p1["source_pr_number"], 123)
            self.assertTrue(p1["is_cross_repo"])
            self.assertIn("Unknown errors", p1["what"])
            self.assertIn("Whitelist permanent errors", p1["action"])
            self.assertEqual(p1["path_hints"], ["src/workers/importer.py", "lib/jobs/runner.ex"])

            p2 = repo_gym.parse_learning_file(freeform)
            self.assertIsNotNone(p2)
            assert p2 is not None
            self.assertIn("explicit option", p2["what"])
            self.assertEqual(p2["action"], "")

    def test_mine_learnings_filters_and_chronological_firewall(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ldir = pathlib.Path(tmp) / "learnings"
            ldir.mkdir()

            def write_l(name: str, body: str) -> None:
                (ldir / name).write_text(body, encoding="utf-8")

            # Kept: pre-cutoff target repo (underscore tag matches hyphen repo name)
            write_l(
                "keep-concurrency.md",
                "---\ncreated: 2026-01-10\ntags: [review-learning, my_service, concurrency, cross-repo]\n"
                "source_pr: https://github.com/example-org/my-service/pull/10\n---\n\n"
                "## What\nLock both tables before committing.\n\n## What to do instead\nExtend the shared lock.\n",
            )
            # Excluded: other repo
            write_l(
                "other-repo.md",
                "---\ncreated: 2026-01-10\ntags: [review-learning, other-service, concurrency]\n"
                "source_pr: https://github.com/example-org/other-service/pull/11\n---\n\n## What\nOther.\n",
            )
            # Excluded: reviewer-meta
            write_l(
                "meta-scoring.md",
                "---\ncreated: 2026-01-10\ntags: [review-learning, my-service, meta-review, false-positive]\n"
                "source_pr: https://github.com/example-org/my-service/pull/12\n---\n\n## What\nBot scoring rule.\n",
            )
            # Excluded: holdout PR number even though date is older
            write_l(
                "holdout-pr.md",
                "---\ncreated: 2026-01-10\ntags: [review-learning, my-service, validation]\n"
                "source_pr: https://github.com/example-org/my-service/pull/99\n---\n\n## What\nHoldout leak.\n",
            )
            # Excluded: same calendar day as cutoff
            write_l(
                "same-day-cutoff.md",
                "---\ncreated: 2026-02-01\ntags: [review-learning, my-service, validation]\n"
                "source_pr: https://github.com/example-org/my-service/pull/20\n---\n\n## What\nSame day.\n",
            )
            # Excluded: undated
            write_l(
                "undated-entry.md",
                "---\ntags: [review-learning, my-service, validation]\n---\n\n## What\nNo date.\n",
            )

            cutoff_ts = repo_gym.parse_iso_timestamp("2026-02-01T15:00:00Z")
            res = repo_gym.mine_learnings_dir(
                learnings_dir=ldir,
                target_repos=["my-service"],
                cutoff_ts=cutoff_ts,
                holdout_pr_numbers={99},
                include_meta=False,
                allow_undated=False,
                max_learnings=10,
            )
            st = res["stats"]
            self.assertEqual(st["total_scanned"], 6)
            self.assertEqual(st["kept_count"], 1)
            self.assertEqual(st["excluded_other_repo"], 1)
            self.assertEqual(st["excluded_meta"], 1)
            self.assertEqual(st["excluded_holdout_pr"], 1)
            self.assertEqual(st["excluded_post_cutoff"], 1)
            self.assertEqual(st["excluded_undated"], 1)
            self.assertEqual([e["slug"] for e in res["kept"]], ["keep-concurrency"])

            # Opt-in flags allow meta and undated entries while still enforcing holdout firewall
            res_opt = repo_gym.mine_learnings_dir(
                learnings_dir=ldir,
                target_repos=["my-service"],
                cutoff_ts=cutoff_ts,
                holdout_pr_numbers={99},
                include_meta=True,
                allow_undated=True,
                max_learnings=10,
            )
            self.assertEqual(
                {e["slug"] for e in res_opt["kept"]},
                {"keep-concurrency", "meta-scoring", "undated-entry"},
            )

    def test_cmd_mine_with_learnings_dir_integration(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            repo = base / "my-service"
            ldir = base / "learnings"
            state_dir = base / "state"
            (repo / "src").mkdir(parents=True)
            (repo / "tests").mkdir(parents=True)
            ldir.mkdir()

            _git(repo, "init", "-b", "main")
            (repo / "src" / "app.py").write_text("def f(x):\n    return x\n", encoding="utf-8")
            (repo / "tests" / "test_app.py").write_text(
                "import unittest\nfrom src.app import f\nclass T(unittest.TestCase):\n    def test_f(self): self.assertEqual(f(1), 1)\n",
                encoding="utf-8",
            )
            _commit(repo, "Init app", "2026-01-01T10:00:00Z")

            (repo / "src" / "app.py").write_text("def f(x):\n    return x + 1\n", encoding="utf-8")
            (repo / "tests" / "test_app.py").write_text(
                "import unittest\nfrom src.app import f\nclass T(unittest.TestCase):\n    def test_f(self): self.assertEqual(f(1), 2)\n",
                encoding="utf-8",
            )
            _commit(repo, "Increment return value in app (#50)", "2026-02-10T10:00:00Z")

            (ldir / "keep-me.md").write_text(
                "---\ncreated: 2026-01-15\ntags: [review-learning, my-service, idempotency, cross-repo]\n"
                "source_pr: https://github.com/example-org/my-service/pull/12\n---\n\n"
                "## What\nKeep writes idempotent.\n\n## What to do instead\nUse an idempotency key.\n\n"
                "## Evidence\nAt `src/app.py:1`.\n",
                encoding="utf-8",
            )
            (ldir / "drop-post-cutoff.md").write_text(
                "---\ncreated: 2026-02-10\ntags: [review-learning, my-service, validation]\n"
                "source_pr: https://github.com/example-org/my-service/pull/51\n---\n\n## What\nFuture leak.\n",
                encoding="utf-8",
            )
            (ldir / "drop-meta.md").write_text(
                "---\ncreated: 2026-01-15\ntags: [review-learning, my-service, bot-verdicts]\n---\n\n## What\nMeta.\n",
                encoding="utf-8",
            )

            rc = repo_gym.main([
                "mine", "--repo", str(repo), "--state-dir", str(state_dir),
                "--source", "git", "--holdout-count", "1",
                "--learnings-dir", str(ldir), "--learnings-repo", "my-service",
                "--json",
            ])
            self.assertEqual(rc, 0)

            digest = (state_dir / "train_digest.md").read_text(encoding="utf-8")
            self.assertIn("## 5. Distilled Review-Bot Learnings", digest)
            self.assertIn("keep-me", digest)
            self.assertIn("`[cross-repo]`", digest)
            self.assertIn("`src/app.py`", digest)
            self.assertNotIn("drop-post-cutoff", digest)
            self.assertNotIn("drop-meta", digest)

            fidx = (state_dir / "filtered_learnings_index.md").read_text(encoding="utf-8")
            self.assertIn("keep-me", fidx)
            self.assertNotIn("drop-post-cutoff", fidx)
            self.assertNotIn("drop-meta", fidx)


class TestV040Features(unittest.TestCase):
    def test_audit_harness_stale_path_and_symbol_freshness(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = pathlib.Path(tmp) / "symrepo"
            state_dir = pathlib.Path(tmp) / "state"
            repo.mkdir()
            _git(repo, "init", "-b", "main")
            (repo / "src").mkdir()
            (repo / "src" / "billing.py").write_text(
                "def calculate_invoice_total(items):\n    return sum(items)\n",
                encoding="utf-8",
            )
            _commit(repo, "init billing", "2026-01-01T10:00:00Z")
            # Snapshot empty harness
            repo_gym.main(["snapshot", "--repo", str(repo), "--state-dir", str(state_dir)])
            # Write CLAUDE.md with 1 valid path/symbol, 1 stale path, 1 renamed symbol
            (repo / "CLAUDE.md").write_text(
                "# Repo\n"
                "- Good: `src/billing.py` and `calculate_invoice_total()`\n"
                "- Bad path: `src/legacy_removed.py`\n"
                "- Renamed: `calculate_invoice_totl()`\n",
                encoding="utf-8",
            )
            res = repo_gym.audit_harness(repo, state_dir, check_symbols=True, strict_symbols=False)
            codes = {f["code"] for f in res["findings"]}
            self.assertIn("STALE_PATH_REF", codes)
            self.assertIn("STALE_SYMBOL_REF", codes)
            self.assertTrue(res["passed"])  # WARN by default
            sym_finding = next(f for f in res["findings"] if f["code"] == "STALE_SYMBOL_REF")
            self.assertIn("calculate_invoice_total", sym_finding["message"])

            res_strict = repo_gym.audit_harness(repo, state_dir, check_symbols=True, strict_symbols=True)
            self.assertFalse(res_strict["passed"])

    def test_eval_parallel_workers_and_resume(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = pathlib.Path(tmp) / "parrepo"
            state_dir = pathlib.Path(tmp) / "state"
            worker_log = pathlib.Path(tmp) / "workers.log"
            repo.mkdir()
            _git(repo, "init", "-b", "main")
            (repo / "src").mkdir()
            (repo / "tests").mkdir()
            (repo / "src" / "calc.py").write_text("def add(a, b):\n    return 0\n", encoding="utf-8")
            (repo / "tests" / "test_calc.py").write_text(
                "import unittest\nfrom src.calc import add\nclass T(unittest.TestCase):\n    def test_a(self): self.assertEqual(add(1,2), 0)\n",
                encoding="utf-8",
            )
            _commit(repo, "base", "2026-01-01T10:00:00Z")

            # Training commit
            (repo / "src" / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
            (repo / "tests" / "test_calc.py").write_text(
                "import unittest\nfrom src.calc import add\nclass T(unittest.TestCase):\n    def test_a(self): self.assertEqual(add(2,1), 1)\n",
                encoding="utf-8",
            )
            _commit(repo, "feat: subtract helper", "2026-01-02T10:00:00Z")

            # Holdout commit
            (repo / "src" / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
            (repo / "tests" / "test_calc.py").write_text(
                "import unittest\nfrom src.calc import add\nclass T(unittest.TestCase):\n    def test_a(self): self.assertEqual(add(2,3), 5)\n",
                encoding="utf-8",
            )
            _commit(repo, "fix: real add", "2026-01-03T10:00:00Z")

            # Mock claude script that solves the task and logs REPO_GYM_WORKER_ID
            mock_claude = pathlib.Path(tmp) / "mock_claude.py"
            mock_claude.write_text(
                "#!/usr/bin/env python3\n"
                "import json, os, pathlib, sys\n"
                "_ = sys.stdin.read()\n"
                f"open({str(worker_log)!r}, 'a').write(os.environ.get('REPO_GYM_WORKER_ID', '') + '\\n')\n"
                "if pathlib.Path('CLAUDE.md').exists():\n"
                "    pathlib.Path('src/calc.py').write_text('def add(a, b):\\n    return a + b\\n')\n"
                "print(json.dumps({'type':'assistant','message':{'content':[{'type':'tool_use','name':'Edit'}]}}))\n"
                "print(json.dumps({'type':'result','num_turns':1,'total_cost_usd':0.01,'result':'ok'}))\n",
                encoding="utf-8",
            )
            mock_claude.chmod(0o755)

            repo_gym.main(["snapshot", "--repo", str(repo), "--state-dir", str(state_dir)])
            repo_gym.main([
                "mine", "--repo", str(repo), "--state-dir", str(state_dir),
                "--source", "git", "--holdout-count", "1",
            ])
            (repo / "CLAUDE.md").write_text("# Harness\nUse `src/calc.py`.\n", encoding="utf-8")

            rc = repo_gym.main([
                "eval", "--repo", str(repo), "--state-dir", str(state_dir),
                "--test-cmd", f"{sys.executable} -m unittest tests/test_calc.py",
                "--claude-cmd", str(mock_claude),
                "--limit", "1", "--trials", "2", "--workers", "2", "--json",
            ])
            self.assertEqual(rc, 0)
            rep = json.loads((state_dir / "runs" / "latest.json").read_text(encoding="utf-8"))
            self.assertEqual(rep["workers"], 2)
            self.assertEqual(rep["scorecard"]["baseline_trial_passes"], 0)
            self.assertEqual(rep["scorecard"]["treated_trial_passes"], 2)
            logged = [ln.strip() for ln in worker_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(logged), 4)
            self.assertTrue(set(logged).issubset({"1", "2"}))

            # Test --resume skips completed trials and checks fingerprint
            run_id = rep["run_id"]
            partial_p = state_dir / "runs" / run_id / "partial.jsonl"
            lines = partial_p.read_text(encoding="utf-8").splitlines()
            partial_p.write_text("\n".join(lines[:2]) + "\n", encoding="utf-8")
            worker_log.write_text("", encoding="utf-8")
            rc_res = repo_gym.main([
                "eval", "--repo", str(repo), "--state-dir", str(state_dir),
                "--test-cmd", f"{sys.executable} -m unittest tests/test_calc.py",
                "--claude-cmd", str(mock_claude),
                "--limit", "1", "--trials", "2", "--workers", "2",
                "--resume", run_id, "--json",
            ])
            self.assertEqual(rc_res, 0)
            resumed_logged = [ln.strip() for ln in worker_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(resumed_logged), 2)  # Only the 2 remaining trials ran!

            # Mismatched harness fingerprint must return exit code 2 (RESUME_MISMATCH)
            (repo / "CLAUDE.md").write_text("# Changed Harness\n", encoding="utf-8")
            rc_mismatch = repo_gym.main([
                "eval", "--repo", str(repo), "--state-dir", str(state_dir),
                "--test-cmd", f"{sys.executable} -m unittest tests/test_calc.py",
                "--claude-cmd", str(mock_claude),
                "--resume", run_id,
            ])
            self.assertEqual(rc_mismatch, 2)

    def test_guide_spatio_temporal_navigation_and_holdout_safety(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = pathlib.Path(tmp) / "guiderepo"
            state_dir = pathlib.Path(tmp) / "state"
            repo.mkdir()
            _git(repo, "init", "-b", "main")
            (repo / "src").mkdir()
            (repo / "tests").mkdir()
            (repo / ".claude" / "rules").mkdir(parents=True)
            (repo / "src" / "invoice.py").write_text("def compute_invoice_tax(x):\n    return x\n", encoding="utf-8")
            (repo / "src" / "ledger.py").write_text("def post_ledger_entry(x):\n    return x\n", encoding="utf-8")
            (repo / "tests" / "test_invoice.py").write_text("import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): pass\n", encoding="utf-8")
            (repo / ".claude" / "rules" / "billing.md").write_text(
                "---\npaths:\n  - src/invoice.py\n---\nCheck rounding.\n",
                encoding="utf-8",
            )
            _commit(repo, "base", "2026-01-01T10:00:00Z")

            # Training bugfix PR touching invoice.py + ledger.py together
            (repo / "src" / "invoice.py").write_text("def compute_invoice_tax(x):\n    return x * 1.1\n", encoding="utf-8")
            (repo / "src" / "ledger.py").write_text("def post_ledger_entry(x):\n    return x * 1.1\n", encoding="utf-8")
            (repo / "tests" / "test_invoice.py").write_text("import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): assert True\n", encoding="utf-8")
            _commit(repo, "fix: invoice tax rounding bug", "2026-01-02T10:00:00Z")

            # Holdout PR touching secret_holdout.py (must NOT appear in train_graph.json)
            (repo / "src" / "secret_holdout.py").write_text("def secret_fn():\n    return 99\n", encoding="utf-8")
            (repo / "tests" / "test_secret.py").write_text("import unittest\nclass S(unittest.TestCase):\n    def test_s(self): assert True\n", encoding="utf-8")
            _commit(repo, "feat: secret holdout feature", "2026-01-03T10:00:00Z")

            repo_gym.main([
                "mine", "--repo", str(repo), "--state-dir", str(state_dir),
                "--source", "git", "--holdout-count", "1",
            ])
            graph = json.loads((state_dir / "train_graph.json").read_text(encoding="utf-8"))
            self.assertNotIn("src/secret_holdout.py", graph["file_touches"])
            self.assertIn("src/ledger.py", graph["cochange"].get("src/invoice.py", {}))

            guide = repo_gym.build_navigation_guide(repo, state_dir, task="", seed_files=["src/invoice.py"])
            self.assertTrue(guide["has_train_graph"])
            ep_files = [e["file"] for e in guide["entrypoints"]]
            self.assertIn("src/invoice.py", ep_files)
            nb_files = [n["file"] for n in guide["cochange_neighbors"]]
            self.assertIn("src/ledger.py", nb_files)
            self.assertIn(".claude/rules/billing.md", guide["active_rules"])


class TestV050Features(unittest.TestCase):
    def test_elixir_predicate_bang_and_stdlib_symbols_and_no_cap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = pathlib.Path(tmp) / "exrepo"
            state_dir = pathlib.Path(tmp) / "state"
            repo.mkdir()
            _git(repo, "init", "-b", "main")
            (repo / "lib").mkdir()
            (repo / "src").mkdir()
            (repo / "lib" / "auth.ex").write_text(
                "defmodule MyApp.Auth do\n"
                "  def valid?(token), do: token != nil\n"
                "  def fetch!(id), do: id\n"
                "  defdelegate refresh(tok), to: MyApp.Token\n"
                "end\n",
                encoding="utf-8",
            )
            (repo / "src" / "client.ts").write_text(
                "export class ApiClient {\n"
                "  public async getUser(id: string) { return id; }\n"
                "}\n",
                encoding="utf-8",
            )
            _commit(repo, "base", "2026-01-01T10:00:00Z")
            repo_gym.main(["snapshot", "--repo", str(repo), "--state-dir", str(state_dir)])
            (repo / "CLAUDE.md").write_text(
                "# Repo\n"
                "- Elixir predicates: `valid?/1`, `fetch!/1`, `refresh/1`, `MyApp.Auth.valid?/1`\n"
                "- Stdlib refs: `DateTime.utc_now/0`, `Decimal.new/1`, `Ecto.Changeset.cast/3`, `URLSearchParams()`\n"
                "- TS method: `getUser()`\n",
                encoding="utf-8",
            )
            res = repo_gym.audit_harness(repo, state_dir, check_symbols=True, strict_symbols=True)
            self.assertTrue(res["passed"], res["findings"])
            self.assertEqual(res["error_count"], 0, res["findings"])

            # Truly missing symbol still fails under --strict-symbols
            (repo / "CLAUDE.md").write_text(
                (repo / "CLAUDE.md").read_text(encoding="utf-8") + "- Missing: `totally_nonexistent_fn/1`\n",
                encoding="utf-8",
            )
            res_fail = repo_gym.audit_harness(repo, state_dir, check_symbols=True, strict_symbols=True)
            self.assertFalse(res_fail["passed"])

    def test_ticket_prompt_and_underspecified_literals(self) -> None:
        pr_body = (
            "Users cannot apply annual discounts during mid-cycle upgrades.\n\n"
            "## Changes made\n"
            "- Edited `billing/prorate.py` to divide by remaining days.\n\n"
            "## Testing\n"
            "- Added unit test verifying 50% discount.\n\n"
            "```python\n"
            "def solution(): return 42\n"
            "```\n"
        )
        ticket = repo_gym.sanitize_prompt("Fix annual discount proration (#12)", pr_body, style="ticket")
        self.assertIn("Users cannot apply annual discounts", ticket)
        self.assertNotIn("Changes made", ticket)
        self.assertNotIn("billing/prorate.py", ticket)
        self.assertNotIn("def solution", ticket)

        patch = (
            "+++ b/tests/test_msg.py\n"
            '+        self.assertEqual(msg, "Your subscription has been successfully upgraded")\n'
            '+        self.assertEqual(ok, "already documented error message here")\n'
        )
        lits = repo_gym.detect_unmentioned_test_literals(
            patch,
            prompt_text="Return already documented error message here on conflict.",
            base_prod_text="",
        )
        self.assertIn("Your subscription has been successfully upgraded", lits)
        self.assertNotIn("already documented error message here", lits)

    def test_task_level_cluster_stats_and_delta_wording(self) -> None:
        # 5 tasks x 3 trials: 1 task dips 1/3 -> 0/3 (5/15 -> 4/15) => NO_DETECTABLE_DIFFERENCE (not REGRESSED)
        rows = []
        for i in range(5):
            if i == 0:
                b_pass = [True, False, False]
                t_pass = [False, False, False]
            elif i < 3:
                b_pass = [True, True, False]
                t_pass = [True, True, False]
            else:
                b_pass = [False, False, False]
                t_pass = [False, False, False]
            rows.append({
                "id": f"t-{i}",
                "label": f"Task {i + 1}",
                "baseline": {"passed": sum(b_pass) >= 2, "trials": [{"passed": p, "num_turns": 10, "tool_calls": 10, "duration_sec": 100.0} for p in b_pass]},
                "treated": {"passed": sum(t_pass) >= 2, "trials": [{"passed": p, "num_turns": 10, "tool_calls": 10, "duration_sec": 105.1} for p in t_pass]},
            })
        sc = repo_gym.compute_scorecard(rows)
        self.assertEqual(sc["verdict"], "NO_DETECTABLE_DIFFERENCE")
        self.assertEqual(sc["always_fail_tasks"], 2)
        self.assertEqual(sc["discriminating_tasks"], 3)
        self.assertEqual(sc["task_permutation_p"], 1.0)
        md = repo_gym.render_scorecard_markdown({
            "run_id": "test-run",
            "baseline_fingerprint": "aaa111222333",
            "treated_fingerprint": "bbb111222333",
            "scorecard": sc,
            "results": rows,
            "skipped": [],
            "redacted": True,
            "rule_coverage": {"validated_count": 5, "tasks_matching_rules": 0, "per_rule": {".claude/rules/billing.md": 0}, "unmatched_rules": [".claude/rules/billing.md"]},
        })
        self.assertIn("5.1% slower", md)
        self.assertNotIn("-5.1% saved", md)
        self.assertIn("parallel tool-use messages", md)
        self.assertIn("No evaluated task exercised", md)

    def test_eval_saves_diffs_prefers_rules_calibrates_and_blind_reviews(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = pathlib.Path(tmp) / "v5repo"
            state_dir = pathlib.Path(tmp) / "state"
            repo.mkdir()
            _git(repo, "init", "-b", "main")
            (repo / "src").mkdir()
            (repo / "tests").mkdir()
            (repo / ".claude" / "rules").mkdir(parents=True)
            (repo / "src" / "other.py").write_text("def other():\n    return 0\n", encoding="utf-8")
            (repo / "tests" / "test_other.py").write_text(
                "import unittest\nfrom src.other import other\nclass O(unittest.TestCase):\n    def test_o(self): self.assertEqual(other(), 0)\n",
                encoding="utf-8",
            )
            (repo / "src" / "billing.py").write_text("def fee(x):\n    return 0\n", encoding="utf-8")
            (repo / "tests" / "test_billing.py").write_text(
                "import unittest\nfrom src.billing import fee\nclass B(unittest.TestCase):\n    def test_b(self): self.assertEqual(fee(10), 0)\n",
                encoding="utf-8",
            )
            _commit(repo, "base", "2026-01-01T10:00:00Z")

            # Training commit
            (repo / "src" / "other.py").write_text("def other():\n    return 1\n", encoding="utf-8")
            (repo / "tests" / "test_other.py").write_text(
                "import unittest\nfrom src.other import other\nclass O(unittest.TestCase):\n    def test_o(self): self.assertEqual(other(), 1)\n",
                encoding="utf-8",
            )
            _commit(repo, "train: update other", "2026-01-02T10:00:00Z")

            # Holdout 1 (older, touches billing.py which matches new rule!)
            (repo / "src" / "billing.py").write_text("def fee(x):\n    return x * 2\n", encoding="utf-8")
            (repo / "tests" / "test_billing.py").write_text(
                "import unittest\nfrom src.billing import fee\nclass B(unittest.TestCase):\n    def test_b(self): self.assertEqual(fee(10), 20)\n",
                encoding="utf-8",
            )
            _commit(repo, "fix: billing fee calculation", "2026-01-03T10:00:00Z")

            # Holdout 2 (newer, touches other.py which does NOT match new rule)
            (repo / "src" / "other.py").write_text("def other():\n    return 2\n", encoding="utf-8")
            (repo / "tests" / "test_other.py").write_text(
                "import unittest\nfrom src.other import other\nclass O(unittest.TestCase):\n    def test_o(self): self.assertEqual(other(), 2)\n",
                encoding="utf-8",
            )
            _commit(repo, "fix: other return value", "2026-01-04T10:00:00Z")

            repo_gym.main(["snapshot", "--repo", str(repo), "--state-dir", str(state_dir)])
            repo_gym.main([
                "mine", "--repo", str(repo), "--state-dir", str(state_dir),
                "--source", "git", "--holdout-count", "2",
            ])
            (repo / ".claude" / "rules" / "billing.md").write_text(
                "---\npaths:\n  - src/billing.py\n---\nDouble the fee.\n",
                encoding="utf-8",
            )

            # Mock claude: solves billing on treated, leaves a comment diff on baseline
            mock_claude = pathlib.Path(tmp) / "mock_claude.py"
            mock_claude.write_text(
                "#!/usr/bin/env python3\n"
                "import json, pathlib, sys\n"
                "prompt = sys.stdin.read()\n"
                "if 'blind senior code reviewer' in prompt:\n"
                "    # Prefer whichever solution contains 'return x * 2'\n"
                "    a_part = prompt.split('--- SOLUTION B ---')[0]\n"
                "    winner = 'A' if 'return x * 2' in a_part else 'B'\n"
                "    print(json.dumps({'type':'result','result':json.dumps({'winner':winner,'reason':'Correctly doubles fee'})}))\n"
                "    sys.exit(0)\n"
                "if pathlib.Path('.claude/rules/billing.md').exists():\n"
                "    pathlib.Path('src/billing.py').write_text('def fee(x):\\n    return x * 2\\n')\n"
                "else:\n"
                "    pathlib.Path('src/billing.py').write_text('def fee(x):\\n    return 0\\n')\n"
                "print(json.dumps({'type':'assistant','message':{'content':[{'type':'tool_use','name':'Edit'}]}}))\n"
                "print(json.dumps({'type':'result','num_turns':1,'total_cost_usd':0.01,'result':'ok'}))\n",
                encoding="utf-8",
            )
            mock_claude.chmod(0o755)

            rc = repo_gym.main([
                "eval", "--repo", str(repo), "--state-dir", str(state_dir),
                "--test-cmd", f"{sys.executable} -m unittest {{test_files}}",
                "--claude-cmd", str(mock_claude),
                "--limit", "1", "--trials", "1", "--prefer-rule-covered", "--json",
            ])
            self.assertEqual(rc, 0)
            rep = json.loads((state_dir / "runs" / "latest.json").read_text(encoding="utf-8"))
            self.assertEqual(rep["rule_coverage"]["tasks_matching_rules"], 1)
            self.assertEqual(rep["rule_coverage"]["per_rule"][".claude/rules/billing.md"], 1)
            # Saved diffs exist even without --keep-worktrees
            diff_p = pathlib.Path(rep["results"][0]["treated"]["trials"][0]["diff_path"])
            self.assertTrue(diff_p.is_file())
            self.assertIn("return x * 2", diff_p.read_text(encoding="utf-8"))

            # Blind review picks TREATED cleanly
            rev = repo_gym.run_blind_review(repo, state_dir, run_id=rep["run_id"], claude_cmd=str(mock_claude))
            self.assertEqual(rev["pairs_reviewed"], 1)
            self.assertEqual(rev["treated_wins"], 1)
            self.assertEqual(rev["baseline_wins"], 0)

    def test_v051_zero_edit_setup_flag_and_screening_cost_included(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = pathlib.Path(tmp) / "repo"
            state_dir = pathlib.Path(tmp) / "state"
            repo.mkdir()
            _git(repo, "init")
            (repo / "src").mkdir()
            (repo / "tests").mkdir()
            for i in range(4):
                (repo / "src" / f"m{i}.py").write_text(f"def fn{i}():\n    return 0\n", encoding="utf-8")
                (repo / "tests" / f"test_m{i}.py").write_text(
                    f"import unittest\nfrom src.m{i} import fn{i}\n"
                    f"class T{i}(unittest.TestCase):\n    def test_t(self): self.assertEqual(fn{i}(), 0)\n",
                    encoding="utf-8",
                )
            _commit(repo, "base", "2026-01-01T10:00:00Z")

            for i in range(4):
                (repo / "src" / f"m{i}.py").write_text(f"def fn{i}():\n    return 1\n", encoding="utf-8")
                (repo / "tests" / f"test_m{i}.py").write_text(
                    f"import unittest\nfrom src.m{i} import fn{i}\n"
                    f"class T{i}(unittest.TestCase):\n    def test_t(self): self.assertEqual(fn{i}(), 1)\n",
                    encoding="utf-8",
                )
                _commit(repo, f"fix: task {i}", f"2026-01-0{i + 2}T10:00:00Z")

            repo_gym.main(["snapshot", "--repo", str(repo), "--state-dir", str(state_dir)])
            repo_gym.main([
                "mine", "--repo", str(repo), "--state-dir", str(state_dir),
                "--source", "git", "--holdout-count", "4",
            ])

            # Mock claude that edits NO files and charges $0.25 per run
            mock_claude = pathlib.Path(tmp) / "mock_claude.py"
            mock_claude.write_text(
                "#!/usr/bin/env python3\n"
                "import json, sys\n"
                "sys.stdin.read()\n"
                "print(json.dumps({'type':'result','num_turns':1,'total_cost_usd':0.25,'result':'no edits'}))\n",
                encoding="utf-8",
            )
            mock_claude.chmod(0o755)

            rc = repo_gym.main([
                "eval", "--repo", str(repo), "--state-dir", str(state_dir),
                "--test-cmd", f"{sys.executable} -m unittest {{test_files}}",
                "--claude-cmd", str(mock_claude),
                "--limit", "2", "--trials", "1", "--calibrate-baseline", "2", "--json",
            ])
            self.assertEqual(rc, 0)
            rep = json.loads((state_dir / "runs" / "latest.json").read_text(encoding="utf-8"))
            skipped_reasons = [s["reason"] for s in rep["skipped"]]
            self.assertEqual(skipped_reasons, ["SKIPPED_SETUP_NO_EDITS"] * 3)
            self.assertTrue(rep["calibration_summary"]["stopped_early_setup"])
            self.assertEqual(rep["calibration_summary"]["runs"], 6)
            self.assertEqual(rep["calibration_summary"]["no_edit_runs"], 6)
            self.assertAlmostEqual(rep["scorecard"]["calibration_cost_usd"], 1.5, places=4)
            self.assertAlmostEqual(rep["scorecard"]["total_cost_usd"], 1.5, places=4)
            md = repo_gym.render_scorecard_markdown(rep)
            self.assertIn("screening `$1.5000`", md)

            # Scorecard should count zero-edit paired trials separately from always-fail tasks
            sc = repo_gym.compute_scorecard([{
                "id": "t1",
                "baseline": {"passed": False, "trials": [{"passed": False, "files_edited": [], "duration_sec": 1.0, "cost_usd": 0.1}]},
                "treated": {"passed": False, "trials": [{"passed": False, "files_edited": [], "duration_sec": 1.0, "cost_usd": 0.1}]},
            }])
            self.assertEqual(sc["zero_edit_tasks"], 1)
            self.assertEqual(sc["zero_edit_trials"], 2)
            self.assertEqual(sc["always_fail_tasks"], 0)
            self.assertTrue(any("changed 0 files" in n for n in sc["notes"]))

    def test_v051_state_dir_under_claude_warning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = pathlib.Path(tmp) / "repo"
            repo.mkdir()
            home_claude = pathlib.Path.home() / ".claude" / "repo-gym-test-state"
            repo_claude = repo / ".claude" / "state"
            safe_dir = pathlib.Path(tmp) / "safe-state"

            w_home = repo_gym.state_dir_claude_warning(repo, home_claude)
            self.assertIsNotNone(w_home)
            self.assertIn("~/.claude", w_home or "")

            w_repo = repo_gym.state_dir_claude_warning(repo, repo_claude)
            self.assertIsNotNone(w_repo)
            self.assertIn(".claude/", w_repo or "")

            self.assertIsNone(repo_gym.state_dir_claude_warning(repo, safe_dir))

    def test_v051_ticket_prompt_preserves_3000_chars_requirements(self) -> None:
        req_text = "Requirement detail sentence. " * 78  # ~2,262 chars
        body = (
            "## Problem\n"
            f"{req_text}\n\n"
            "## Changes made\n"
            "- Edited src/billing.py to multiply by 2.\n"
        )
        ticket = repo_gym.sanitize_prompt("Add fee rounding", body, style="ticket")
        self.assertNotIn("Changes made", ticket)
        self.assertNotIn("multiply by 2", ticket)
        self.assertNotIn("...(truncated)", ticket)
        self.assertGreater(len(ticket), 2200)

        long_body = "x" * 3500
        truncated = repo_gym.sanitize_prompt("Long ticket", long_body, style="ticket")
        self.assertIn("...(truncated)", truncated)
        custom = repo_gym.sanitize_prompt("Custom limit", long_body, style="ticket", max_body_chars=4000)
        self.assertNotIn("...(truncated)", custom)

    def test_v060_blind_review_multi_vote_position_swapped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = pathlib.Path(tmp) / "repo"
            state_dir = pathlib.Path(tmp) / "state"
            run_dir = state_dir / "runs" / "r1"
            diffs_dir = run_dir / "diffs"
            repo.mkdir()
            diffs_dir.mkdir(parents=True)
            b_diff = diffs_dir / "b.diff"
            t_diff = diffs_dir / "t.diff"
            b_diff.write_text("+ return 0\n", encoding="utf-8")
            t_diff.write_text("+ return x * 2\n", encoding="utf-8")
            rep = {
                "run_id": "r1",
                "results": [{
                    "id": "t1",
                    "label": "Task 1",
                    "baseline": {"passed": False, "trials": [{"diff_path": str(b_diff)}]},
                    "treated": {"passed": True, "trials": [{"diff_path": str(t_diff)}]},
                }],
            }
            (run_dir / "report_unredacted.json").write_text(json.dumps(rep), encoding="utf-8")

            # Position-biased judge (always picks A) => inconsistent across swapped votes
            biased_claude = pathlib.Path(tmp) / "biased_claude.py"
            biased_claude.write_text(
                "#!/usr/bin/env python3\n"
                "import json, sys\n"
                "sys.stdin.read()\n"
                "print(json.dumps({'type':'result','num_turns':1,'total_cost_usd':0.02,'result':json.dumps({'winner':'A','reason':'Always picks first'})}))\n",
                encoding="utf-8",
            )
            biased_claude.chmod(0o755)

            rev_b = repo_gym.run_blind_review(repo, state_dir, run_id="r1", claude_cmd=str(biased_claude), votes=3, workers=2)
            self.assertEqual(rev_b["votes_per_pair"], 3)
            self.assertAlmostEqual(rev_b["total_cost_usd"], 0.06, places=4)
            self.assertFalse(rev_b["pairs"][0]["position_consistent"])
            self.assertEqual(rev_b["pairs"][0]["votes_treated"] + rev_b["pairs"][0]["votes_baseline"], 3)

            # Content-based judge => 3/3 unanimous TREATED with position_consistent=True
            good_claude = pathlib.Path(tmp) / "good_claude.py"
            good_claude.write_text(
                "#!/usr/bin/env python3\n"
                "import json, sys\n"
                "prompt = sys.stdin.read()\n"
                "a_part = prompt.split('--- SOLUTION B ---')[0]\n"
                "w = 'A' if 'return x * 2' in a_part else 'B'\n"
                "print(json.dumps({'type':'result','num_turns':1,'total_cost_usd':0.01,'result':json.dumps({'winner':w,'reason':'Doubles fee correctly'})}))\n",
                encoding="utf-8",
            )
            good_claude.chmod(0o755)

            rev_g = repo_gym.run_blind_review(repo, state_dir, run_id="r1", claude_cmd=str(good_claude), votes=3, workers=3)
            self.assertEqual(rev_g["treated_wins"], 1)
            self.assertEqual(rev_g["baseline_wins"], 0)
            self.assertTrue(rev_g["pairs"][0]["position_consistent"])
            self.assertEqual(rev_g["pairs"][0]["votes_treated"], 3)
            self.assertIn("3/3 votes", repo_gym.render_blind_review_markdown(rev_g))

    def test_v060_synthesize_dual_prompt_nudge_bloat_and_rare_critical_rescue(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = pathlib.Path(tmp) / "repo"
            state_dir = pathlib.Path(tmp) / "state"
            repo.mkdir()
            state_dir.mkdir(parents=True)
            _git(repo, "init")
            (repo / "src").mkdir()
            (repo / "src" / "billing.py").write_text("def charge_order(order_id):\n    return order_id\n", encoding="utf-8")
            (repo / "CLAUDE.md").write_text("# Existing Harness\nRun pytest.\n", encoding="utf-8")
            _commit(repo, "init", "2026-01-01T10:00:00Z")

            (state_dir / "train_digest.md").write_text("# Digest\n- Billing orders require skip_webhooks guard.\n", encoding="utf-8")
            # Holdout exists on disk but synthesize must NEVER need/read it
            (state_dir / "holdout.json").write_text("{invalid-json-must-not-be-read", encoding="utf-8")

            mock_claude = pathlib.Path(tmp) / "mock_synth.py"
            mock_claude.write_text(
                "#!/usr/bin/env python3\n"
                "import json, sys\n"
                "prompt = sys.stdin.read()\n"
                "if 'RARE + CRITICAL repository rule candidates' in prompt:\n"
                "    out = [{'id': 'R01', 'verdict': 'keep', 'reason': 'Confirmed hook exists'},\n"
                "           {'id': 'R02', 'verdict': 'keep', 'reason': 'Confirmed hook exists'},\n"
                "           {'id': 'R03', 'verdict': 'keep', 'reason': 'Confirmed hook exists'},\n"
                "           {'id': 'R04', 'verdict': 'keep', 'reason': 'Confirmed hook exists'}]\n"
                "    print(json.dumps({'type':'result','num_turns':1,'total_cost_usd':0.01,'result':json.dumps(out)}))\n"
                "    sys.exit(0)\n"
                "rules = [\n"
                "    {'title': 'Wrap charge_order in transaction', 'rule': 'Call `charge_order()` inside DB transaction.', 'paths': ['src/billing.py'], 'symbols': ['charge_order'], 'severity': 'critical', 'evidence': '4 PRs'},\n"
                "]\n"
                "if '## Existing Harness' in prompt:\n"
                "    rules.append({'title': 'Add docstrings everywhere', 'rule': 'Add docstrings to all helper functions.', 'paths': ['src/billing.py'], 'severity': 'minor', 'evidence': 'style'})\n"
                "if 'slice 1/' in prompt:\n"
                "    rules.append({'title': 'Pass skip_webhooks in background billing updates', 'rule': 'Pass skip_webhooks=True when background workers update orders in `src/billing.py`.', 'paths': ['src/billing.py'], 'severity': 'critical', 'evidence': 'incident'})\n"
                "    rules.append({'title': 'Avoid deleted ghost module', 'rule': 'Never import `src/deleted_ghost.py`.', 'paths': ['src/deleted_ghost.py'], 'severity': 'important', 'evidence': 'old PR'})\n"
                "print(json.dumps({'type':'result','num_turns':1,'total_cost_usd':0.05,'result':json.dumps(rules)}))\n",
                encoding="utf-8",
            )
            mock_claude.chmod(0o755)

            res = repo_gym.run_synthesize(
                repo=repo,
                state_dir=state_dir,
                trees=4,
                workers=2,
                mode="dual",
                claude_cmd=str(mock_claude),
                check_rare=True,
            )
            self.assertEqual(res["trees_valid"], 4)
            self.assertEqual(res["total_from_scratch"], 2)
            self.assertEqual(res["total_review"], 2)
            by_title = {c["title"]: c for c in res["clusters"]}
            self.assertEqual(by_title["Wrap charge_order in transaction"]["recommendation"], "CORE_ADD")
            self.assertEqual(by_title["Wrap charge_order in transaction"]["support_count"], 4)
            self.assertEqual(by_title["Add docstrings everywhere"]["recommendation"], "DROP_NUDGE_BLOAT")
            self.assertEqual(by_title["Add docstrings everywhere"]["from_scratch_count"], 0)
            self.assertEqual(by_title["Pass skip_webhooks in background billing updates"]["recommendation"], "KEEP_RARE_CRITICAL")
            self.assertEqual(by_title["Pass skip_webhooks in background billing updates"]["checker_verdict"], "kept")
            self.assertEqual(by_title["Avoid deleted ghost module"]["recommendation"], "DROP_STALE")
            self.assertTrue((state_dir / "synthesis" / "report.json").is_file())
            self.assertTrue((state_dir / "synthesis" / "shortlist.md").is_file())
            self.assertGreater(res["total_cost_usd"], 0.2)
            md = repo_gym.render_synthesis_markdown(res)
            self.assertIn("KEEP_RARE_CRITICAL", md)
            self.assertIn("DROP_NUDGE_BLOAT", md)

    def test_v070_blind_review_bugs_fixed_unreadable_truncation_task_prompt_and_clean_cwd(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = pathlib.Path(tmp) / "repo"
            state_dir = pathlib.Path(tmp) / "state"
            run_dir = state_dir / "runs" / "r1"
            diffs_dir = run_dir / "diffs"
            repo.mkdir()
            diffs_dir.mkdir(parents=True)
            (repo / "CLAUDE.md").write_text("SECRET_HARNESS_MARKER\n", encoding="utf-8")

            b_diff = diffs_dir / "b.diff"
            t_diff = diffs_dir / "t.diff"
            b_diff.write_text("+ " + ("a" * 800) + "\n", encoding="utf-8")
            t_diff.write_text("+ " + ("b" * 800) + "\n", encoding="utf-8")
            rep = {
                "run_id": "r1",
                "results": [{
                    "id": "t1",
                    "label": "Task 1",
                    "prompt": "TASK_DESC_UNIQUE_MARKER: mask customer email in logs.",
                    "baseline": {"passed": False, "trials": [{"diff_path": str(b_diff)}]},
                    "treated": {"passed": True, "trials": [{"diff_path": str(t_diff)}]},
                }],
            }
            (run_dir / "report_unredacted.json").write_text(json.dumps(rep), encoding="utf-8")

            # Mock judge verifies --tools "", empty cwd (no CLAUDE.md), task description present,
            # and returns unreadable prose so retry + UNREADABLE verdict are exercised.
            mock_bad = pathlib.Path(tmp) / "mock_bad_judge.py"
            mock_bad.write_text(
                "#!/usr/bin/env python3\n"
                "import json, pathlib, sys\n"
                "args = sys.argv[1:]\n"
                "prompt = sys.stdin.read()\n"
                "assert '--tools' in args and args[args.index('--tools') + 1] == '', args\n"
                "assert not pathlib.Path('CLAUDE.md').exists(), 'judge ran inside repo!'\n"
                "assert 'TASK_DESC_UNIQUE_MARKER' in prompt, 'missing task prompt!'\n"
                "assert 'TRUNCATED:' in prompt, 'missing truncation note!'\n"
                "print(json.dumps({'type':'result','num_turns':1,'total_cost_usd':0.01,'result':'I tried to use a tool and failed'}))\n",
                encoding="utf-8",
            )
            mock_bad.chmod(0o755)

            rev = repo_gym.run_blind_review(
                repo, state_dir, run_id="r1", claude_cmd=str(mock_bad), votes=2, workers=1, max_diff_chars=500,
            )
            self.assertEqual(rev["unreadable_pairs"], 1)
            self.assertEqual(rev["ties"], 0)
            self.assertEqual(rev["truncated_pairs"], 1)
            self.assertEqual(rev["pairs"][0]["winner"], "UNREADABLE")
            self.assertTrue(rev["pairs"][0]["truncated"])
            # Each vote retried once => 4 attempts * $0.01 = $0.04
            self.assertAlmostEqual(rev["total_cost_usd"], 0.04, places=4)
            md = repo_gym.render_blind_review_markdown(rev)
            self.assertIn("Unreadable:", md)
            self.assertIn("Truncated diffs:", md)

    def test_v070_eval_safe_calibration_transcripts_e2e_skip_fairness_and_max_cost(self) -> None:
        # 1. E2E-only PRs skipped by default, allowed with include_e2e=True
        e2e_item = {
            "id": "pr-99",
            "title": "fix checkout flow button",
            "base_commit": "aaa",
            "head_commit": "bbb",
            "additions": 20,
            "deletions": 5,
            "files": ["src/checkout.tsx", "e2e/checkout.spec.ts"],
        }
        ok_def, reason_def = repo_gym.is_item_eligible(e2e_item, max_files=12, max_diff_lines=600)
        self.assertFalse(ok_def)
        self.assertEqual(reason_def, "e2e_only_tests")
        ok_inc, _ = repo_gym.is_item_eligible(e2e_item, max_files=12, max_diff_lines=600, include_e2e=True)
        self.assertTrue(ok_inc)

        # 2. Safe calibration keeps 0/K baseline tasks when edits were made, saves transcripts,
        # caches --fairness-check, and respects --max-cost
        with tempfile.TemporaryDirectory() as tmp:
            repo = pathlib.Path(tmp) / "repo"
            state_dir = pathlib.Path(tmp) / "state"
            repo.mkdir()
            _git(repo, "init")
            (repo / "src").mkdir()
            (repo / "tests").mkdir()
            (repo / "src" / "app.py").write_text("def val():\n    return 0\n", encoding="utf-8")
            (repo / "tests" / "test_app.py").write_text(
                "import unittest\nfrom src.app import val\nclass T(unittest.TestCase):\n    def test_v(self): self.assertEqual(val(), 0)\n",
                encoding="utf-8",
            )
            _commit(repo, "base", "2026-01-01T10:00:00Z")
            (repo / "src" / "app.py").write_text("def val():\n    return 42\n", encoding="utf-8")
            (repo / "tests" / "test_app.py").write_text(
                "import unittest\nfrom src.app import val\nclass T(unittest.TestCase):\n    def test_v(self): self.assertEqual(val(), 42)\n",
                encoding="utf-8",
            )
            _commit(repo, "fix: return 42 from val", "2026-01-02T10:00:00Z")

            repo_gym.main(["snapshot", "--repo", str(repo), "--state-dir", str(state_dir)])
            repo_gym.main([
                "mine", "--repo", str(repo), "--state-dir", str(state_dir),
                "--source", "git", "--holdout-count", "1",
            ])
            (repo / "CLAUDE.md").write_text("Return 42 from val().\n", encoding="utf-8")

            mock_claude = pathlib.Path(tmp) / "mock_claude.py"
            mock_claude.write_text(
                "#!/usr/bin/env python3\n"
                "import json, pathlib, sys\n"
                "prompt = sys.stdin.read()\n"
                "if 'benchmark task is FAIR' in prompt:\n"
                "    print(json.dumps({'type':'result','num_turns':1,'total_cost_usd':0.05,'result':json.dumps({'verdict':'FAIR','reason':'clear task'})}))\n"
                "    sys.exit(0)\n"
                "if pathlib.Path('CLAUDE.md').exists():\n"
                "    pathlib.Path('src/app.py').write_text('def val():\\n    return 42\\n')\n"
                "else:\n"
                "    pathlib.Path('src/app.py').write_text('def val():\\n    return 1\\n')\n"
                "print(json.dumps({'type':'assistant','message':{'content':[{'type':'tool_use','name':'Edit'}]}}))\n"
                "print(json.dumps({'type':'result','num_turns':1,'total_cost_usd':0.10,'result':'done'}))\n",
                encoding="utf-8",
            )
            mock_claude.chmod(0o755)

            rc = repo_gym.main([
                "eval", "--repo", str(repo), "--state-dir", str(state_dir),
                "--test-cmd", f"{sys.executable} -m unittest {{test_files}}",
                "--claude-cmd", str(mock_claude),
                "--limit", "1", "--trials", "1", "--calibrate-baseline", "2",
                "--fairness-check", "--max-cost", "1.0", "--json",
            ])
            self.assertEqual(rc, 0)
            rep = json.loads((state_dir / "runs" / "latest.json").read_text(encoding="utf-8"))
            # 0/2 baseline task was KEPT (not dropped!) and treated solved it!
            self.assertEqual(rep["scorecard"]["validated_count"], 1)
            self.assertEqual(rep["scorecard"]["treated_trial_passes"], 1)
            self.assertEqual(rep["scorecard"]["baseline_trial_passes"], 0)
            self.assertAlmostEqual(rep["scorecard"]["fairness_cost_usd"], 0.05, places=4)
            self.assertAlmostEqual(rep["scorecard"]["calibration_cost_usd"], 0.20, places=4)
            self.assertAlmostEqual(rep["scorecard"]["eval_cost_usd"], 0.20, places=4)
            self.assertAlmostEqual(rep["scorecard"]["total_cost_usd"], 0.45, places=4)
            # Transcript saved on disk
            t_path = pathlib.Path(rep["results"][0]["treated"]["trials"][0]["transcript_path"])
            self.assertTrue(t_path.is_file())
            self.assertTrue((state_dir / "fairness_cache.json").is_file())

    def test_v070_probe_rule_targeted_eval_keep_prune_and_rewrite(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = pathlib.Path(tmp) / "repo"
            state_dir = pathlib.Path(tmp) / "state"
            repo.mkdir()
            _git(repo, "init")
            (repo / "src").mkdir()
            (repo / ".claude" / "rules").mkdir(parents=True)
            (repo / "src" / "service.py").write_text("def handle(x):\n    return x\n", encoding="utf-8")
            _commit(repo, "base", "2026-01-01T10:00:00Z")

            repo_gym.main(["snapshot", "--repo", str(repo), "--state-dir", str(state_dir)])
            (repo / ".claude" / "rules" / "masking.md").write_text("---\npaths:\n  - src/**\n---\nMask emails in logs.\n", encoding="utf-8")
            (repo / ".claude" / "rules" / "obvious.md").write_text("---\npaths:\n  - src/**\n---\nUse valid Python syntax.\n", encoding="utf-8")
            (repo / ".claude" / "rules" / "vague.md").write_text("---\npaths:\n  - src/**\n---\nWrite clean code.\n", encoding="utf-8")

            probes_file = pathlib.Path(tmp) / "probes.json"
            probes_file.write_text(json.dumps([
                {"id": "p-mask", "rule_file": ".claude/rules/masking.md", "prompt": "Add logging to handle()", "adherence_rubric": "mask email"},
                {"id": "p-obv", "rule_file": ".claude/rules/obvious.md", "prompt": "Add helper to handle()", "adherence_rubric": "valid python"},
                {"id": "p-vague", "rule_file": ".claude/rules/vague.md", "prompt": "Refactor handle()", "adherence_rubric": "specific clean pattern"},
            ]), encoding="utf-8")

            mock_claude = pathlib.Path(tmp) / "mock_probe.py"
            mock_claude.write_text(
                "#!/usr/bin/env python3\n"
                "import json, pathlib, sys\n"
                "prompt = sys.stdin.read()\n"
                "if 'grading whether a candidate code patch' in prompt:\n"
                "    if 'mask email' in prompt:\n"
                "        v = 'FOLLOWED' if 'masked_email' in prompt else 'VIOLATED'\n"
                "    elif 'valid python' in prompt:\n"
                "        v = 'FOLLOWED'\n"
                "    else:\n"
                "        v = 'VIOLATED'\n"
                "    print(json.dumps({'type':'result','num_turns':1,'total_cost_usd':0.01,'result':json.dumps({'verdict':v,'quote':'x','reason':'checked'})}))\n"
                "    sys.exit(0)\n"
                "if pathlib.Path('.claude/rules/masking.md').exists() and 'Add logging' in prompt:\n"
                "    pathlib.Path('src/service.py').write_text('def handle(x):\\n    print(\"masked_email\")\\n    return x\\n')\n"
                "else:\n"
                "    pathlib.Path('src/service.py').write_text('def handle(x):\\n    print(\"raw\")\\n    return x\\n')\n"
                "print(json.dumps({'type':'assistant','message':{'content':[{'type':'tool_use','name':'Edit'}]}}))\n"
                "print(json.dumps({'type':'result','num_turns':1,'total_cost_usd':0.02,'result':'ok'}))\n",
                encoding="utf-8",
            )
            mock_claude.chmod(0o755)

            res = repo_gym.run_probe(
                repo=repo,
                state_dir=state_dir,
                probes_file=str(probes_file),
                workers=2,
                claude_cmd=str(mock_claude),
            )
            by_rule = {r["rule_file"]: r["outcome"] for r in res["rules"]}
            self.assertEqual(by_rule[".claude/rules/masking.md"], "KEEP")
            self.assertEqual(by_rule[".claude/rules/obvious.md"], "PRUNE_REDUNDANT")
            self.assertEqual(by_rule[".claude/rules/vague.md"], "REWRITE_INEFFECTIVE")
            self.assertGreater(res["total_cost_usd"], 0.1)
            self.assertTrue((state_dir / "probes" / "latest.json").is_file())
            md = repo_gym.render_probe_markdown(res)
            self.assertIn("PRUNE_REDUNDANT", md)
            self.assertIn("REWRITE_INEFFECTIVE", md)

    def test_v071_json_extractor_handles_braces_in_quotes_and_unreadable_fairness(self) -> None:
        # 1. Blind review JSON with {} inside quoted code
        rev_stdout = json.dumps({
            "type": "result",
            "num_turns": 1,
            "result": 'Here is my verdict:\n{"winner": "B", "reason": "Uses safe destructuring `const { email, ...rest } = user;` and handles {:ok, val}"}\n',
        })
        parsed_rev = repo_gym._parse_review_json(rev_stdout)
        self.assertTrue(parsed_rev["readable"])
        self.assertEqual(parsed_rev["winner"], "B")
        self.assertIn("{ email, ...rest }", parsed_rev["reason"])

        # 2. Probe adherence grader with {} inside verbatim diff quote
        with tempfile.TemporaryDirectory() as tmp:
            repo = pathlib.Path(tmp) / "repo"
            state_dir = pathlib.Path(tmp) / "state"
            repo.mkdir()
            state_dir.mkdir()
            empty_mcp = state_dir / "empty_mcp.json"
            empty_mcp.write_text('{"mcpServers":{}}\n', encoding="utf-8")

            mock_brace_judge = pathlib.Path(tmp) / "mock_brace_judge.py"
            mock_brace_judge.write_text(
                "#!/usr/bin/env python3\n"
                "import json, sys\n"
                "sys.stdin.read()\n"
                "inner = json.dumps({'verdict': 'FOLLOWED', 'quote': 'const { email } = sanitize(user);', 'reason': 'Returned {:ok, masked}'})\n"
                "print(json.dumps({'type':'result','num_turns':1,'total_cost_usd':0.01,'result': '```json\\n' + inner + '\\n```'}))\n",
                encoding="utf-8",
            )
            mock_brace_judge.chmod(0o755)

            grade = repo_gym._grade_probe_adherence(
                repo=repo,
                probe={"prompt": "log user", "adherence_rubric": "mask email"},
                diff_text="+ const { email } = sanitize(user);\n",
                files_edited=["src/a.ts"],
                claude_cmd=str(mock_brace_judge),
                model=None,
                empty_mcp_path=empty_mcp,
                timeout=30,
            )
            self.assertEqual(grade["verdict"], "FOLLOWED")
            self.assertIn("{ email }", grade["quote"])

            # 3. Fairness check returns UNREADABLE (NOT FAIR!) and does NOT cache it
            mock_unred = pathlib.Path(tmp) / "mock_unred.py"
            mock_unred.write_text(
                "#!/usr/bin/env python3\n"
                "import json, sys\n"
                "sys.stdin.read()\n"
                "print(json.dumps({'type':'result','num_turns':1,'total_cost_usd':0.01,'result':'garbled non-json response'}))\n",
                encoding="utf-8",
            )
            mock_unred.chmod(0o755)

            fc = repo_gym._check_task_fairness(
                repo=repo,
                state_dir=state_dir,
                task={"id": "t1", "prompt": "do x", "test_patch_sha256": "abc"},
                prompt_style="pr",
                claude_cmd=str(mock_unred),
                model=None,
                empty_mcp_path=empty_mcp,
                timeout=30,
            )
            self.assertEqual(fc["verdict"], "UNREADABLE")
            self.assertAlmostEqual(fc["cost_usd"], 0.02, places=4)
            self.assertFalse((state_dir / "fairness_cache.json").exists())

    def test_v071_probe_validates_repo_refs_and_flags_no_edit_as_invalid_probe(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = pathlib.Path(tmp) / "repo"
            state_dir = pathlib.Path(tmp) / "state"
            repo.mkdir()
            _git(repo, "init")
            (repo / "src").mkdir()
            (repo / ".claude" / "rules").mkdir(parents=True)
            (repo / "src" / "real.py").write_text("def real_fn():\n    return 1\n", encoding="utf-8")
            _commit(repo, "base", "2026-01-01T10:00:00Z")

            repo_gym.main(["snapshot", "--repo", str(repo), "--state-dir", str(state_dir)])
            (repo / ".claude" / "rules" / "r1.md").write_text("---\npaths:\n  - src/**\n---\nCheck real_fn.\n", encoding="utf-8")

            tracked = repo_gym.git_tracked_files(repo)
            sym_idx = repo_gym.build_head_symbol_index(repo, tracked)
            v_bad = repo_gym.validate_probe_against_repo(
                repo,
                {"prompt": "Update `missing_fn()` in `src/ghost.py`.", "target_files": ["src/ghost.py"]},
                tracked,
                sym_index=sym_idx,
            )
            self.assertFalse(v_bad["valid"])
            self.assertIn("src/ghost.py", v_bad["missing_files"])
            self.assertIn("missing_fn", v_bad["missing_symbols"])

            probes_file = pathlib.Path(tmp) / "probes.json"
            probes_file.write_text(json.dumps([
                {"id": "p-ghost", "rule_file": ".claude/rules/r1.md", "prompt": "Edit `src/ghost.py`.", "target_files": ["src/ghost.py"], "adherence_rubric": "x"},
                {"id": "p-noedit", "rule_file": ".claude/rules/r1.md", "prompt": "Inspect `real_fn()` in `src/real.py`.", "target_files": ["src/real.py"], "adherence_rubric": "x"},
            ]), encoding="utf-8")

            # Mock agent makes 0 edits on p-noedit
            mock_noop = pathlib.Path(tmp) / "mock_noop.py"
            mock_noop.write_text(
                "#!/usr/bin/env python3\n"
                "import json, sys\n"
                "sys.stdin.read()\n"
                "print(json.dumps({'type':'result','num_turns':1,'total_cost_usd':0.01,'result':'nothing to change'}))\n",
                encoding="utf-8",
            )
            mock_noop.chmod(0o755)

            res = repo_gym.run_probe(
                repo=repo,
                state_dir=state_dir,
                probes_file=str(probes_file),
                workers=1,
                claude_cmd=str(mock_noop),
            )
            self.assertEqual(res["probes_count"], 1)
            self.assertEqual(len(res["invalid_probes"]), 1)
            self.assertEqual(res["invalid_probes"][0]["id"], "p-ghost")
            self.assertEqual(res["rules"][0]["outcome"], "INVALID_PROBE")
            self.assertEqual(res["rules"][0]["baseline_no_edits"], 1)
            self.assertEqual(res["rules"][0]["treated_no_edits"], 1)
            md = repo_gym.render_probe_markdown(res)
            self.assertIn("INVALID_PROBE", md)
            self.assertIn("p-ghost", md)

    def test_v072_actual_rule_loads_vs_static_path_coverage(self) -> None:
        wt = pathlib.Path("/tmp/fake-wt")
        stream = "\n".join([
            json.dumps({"type": "system", "subtype": "init", "rules": [".claude/rules/billing.md"]}),
            json.dumps({"type": "assistant", "message": {"content": [
                {"type": "tool_use", "name": "Read", "input": {"file_path": "/tmp/fake-wt/src/orders.py"}},
            ]}}),
            json.dumps({"type": "result", "num_turns": 1, "total_cost_usd": 0.01, "result": "done"}),
        ])
        parsed = repo_gym._parse_agent_output(stream, wt_path=wt)
        self.assertEqual(parsed["accessed_files"], ["src/orders.py"])
        self.assertEqual(parsed["explicit_rules_loaded"], [".claude/rules/billing.md"])

        harness = {
            ".claude/rules/billing.md": b"---\npaths:\n  - src/billing.py\n---\nCheck fee.\n",
            ".claude/rules/orders.md": b"---\npaths:\n  - src/orders.py\n---\nCheck orders.\n",
            ".claude/rules/unused.md": b"---\npaths:\n  - src/unused.py\n---\nNever hit.\n",
        }
        loaded = repo_gym._detect_loaded_rules(
            harness,
            parsed["explicit_rules_loaded"],
            parsed["accessed_files"],
            edited_files=[],
        )
        self.assertEqual(loaded["rules_loaded"], [".claude/rules/billing.md", ".claude/rules/orders.md"])
        self.assertEqual(loaded["rules_loaded_explicit"], [".claude/rules/billing.md"])
        self.assertEqual(loaded["rules_loaded_triggered"], [".claude/rules/orders.md"])

        cov = repo_gym._compute_rule_coverage(
            validated=[("Task 1", {"prod_files": ["src/unused.py", "src/orders.py"]})],
            rule_globs={
                ".claude/rules/orders.md": ["src/orders.py"],
                ".claude/rules/unused.md": ["src/unused.py"],
            },
            results=[{
                "id": "t1",
                "treated": {"trials": [{"rules_loaded": [".claude/rules/orders.md"], "rules_loaded_explicit": []}]},
            }],
        )
        # Static path match says 1 for unused.md, but actual runtime load says 0!
        self.assertEqual(cov["per_rule"][".claude/rules/unused.md"], 1)
        self.assertEqual(cov["actual_per_rule"][".claude/rules/unused.md"], 0)
        self.assertEqual(cov["actual_per_rule"][".claude/rules/orders.md"], 1)
        self.assertEqual(cov["never_loaded_rules"], [".claude/rules/unused.md"])

    def test_v072_rule_conflict_detection_surfaces_even_when_tests_pass(self) -> None:
        self.assertEqual(
            repo_gym._extract_rule_conflicts(["All tests passed cleanly. Updated src/app.py."]),
            [],
        )
        conflicts = repo_gym._extract_rule_conflicts([
            "Note: .claude/rules/billing.md contradicts AGENTS.md on transaction boundaries."
        ])
        self.assertEqual(len(conflicts), 1)
        self.assertIn("contradicts AGENTS.md", conflicts[0])

        with tempfile.TemporaryDirectory() as tmp:
            repo = pathlib.Path(tmp) / "repo"
            state_dir = pathlib.Path(tmp) / "state"
            repo.mkdir()
            _git(repo, "init")
            (repo / "src").mkdir()
            (repo / "tests").mkdir()
            (repo / ".claude" / "rules").mkdir(parents=True)
            (repo / "src" / "app.py").write_text("def val():\n    return 0\n", encoding="utf-8")
            (repo / "tests" / "test_app.py").write_text(
                "import unittest\nfrom src.app import val\nclass T(unittest.TestCase):\n    def test_v(self): self.assertEqual(val(), 0)\n",
                encoding="utf-8",
            )
            _commit(repo, "base", "2026-01-01T10:00:00Z")
            (repo / "src" / "app.py").write_text("def val():\n    return 1\n", encoding="utf-8")
            (repo / "tests" / "test_app.py").write_text(
                "import unittest\nfrom src.app import val\nclass T(unittest.TestCase):\n    def test_v(self): self.assertEqual(val(), 1)\n",
                encoding="utf-8",
            )
            _commit(repo, "fix: val returns 1", "2026-01-02T10:00:00Z")

            repo_gym.main(["snapshot", "--repo", str(repo), "--state-dir", str(state_dir)])
            repo_gym.main(["mine", "--repo", str(repo), "--state-dir", str(state_dir), "--source", "git", "--holdout-count", "1"])
            (repo / ".claude" / "rules" / "app.md").write_text("---\npaths:\n  - src/app.py\n---\nReturn 1.\n", encoding="utf-8")

            mock_claude = pathlib.Path(tmp) / "mock_conflict.py"
            mock_claude.write_text(
                "#!/usr/bin/env python3\n"
                "import json, pathlib, sys\n"
                "sys.stdin.read()\n"
                "pathlib.Path('src/app.py').write_text('def val():\\n    return 1\\n')\n"
                "print(json.dumps({'type':'assistant','message':{'content':[{'type':'tool_use','name':'Edit','input':{'file_path':'src/app.py'}}]}}))\n"
                "if pathlib.Path('.claude/rules/app.md').exists():\n"
                "    print(json.dumps({'type':'assistant','message':{'content':[{'type':'text','text':'Warning: .claude/rules/app.md conflicts with AGENTS.md about return values.'}]}}))\n"
                "print(json.dumps({'type':'result','num_turns':1,'total_cost_usd':0.01,'result':'done'}))\n",
                encoding="utf-8",
            )
            mock_claude.chmod(0o755)

            rc = repo_gym.main([
                "eval", "--repo", str(repo), "--state-dir", str(state_dir),
                "--test-cmd", f"{sys.executable} -m unittest {{test_files}}",
                "--claude-cmd", str(mock_claude),
                "--limit", "1", "--trials", "1", "--json",
            ])
            self.assertEqual(rc, 0)
            rep = json.loads((state_dir / "runs" / "latest.json").read_text(encoding="utf-8"))
            self.assertEqual(rep["scorecard"]["treated_trial_passes"], 1)
            self.assertEqual(rep["scorecard"]["rule_conflict_trials"], 1)
            self.assertEqual(len(rep["rule_conflicts"]), 1)
            self.assertEqual(rep["rule_coverage"]["actual_per_rule"][".claude/rules/app.md"], 1)
            md = repo_gym.render_scorecard_markdown(rep)
            self.assertIn("Rule Conflicts Reported by Agent", md)
            self.assertIn("actually loaded a changed rule", md)

    def test_v072_no_harm_mode_keeps_baseline_always_pass_tasks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = pathlib.Path(tmp) / "repo"
            state_dir = pathlib.Path(tmp) / "state"
            repo.mkdir()
            _git(repo, "init")
            (repo / "src").mkdir()
            (repo / "tests").mkdir()
            (repo / "src" / "app.py").write_text("def val():\n    return 0\n", encoding="utf-8")
            (repo / "tests" / "test_app.py").write_text(
                "import unittest\nfrom src.app import val\nclass T(unittest.TestCase):\n    def test_v(self): self.assertEqual(val(), 0)\n",
                encoding="utf-8",
            )
            _commit(repo, "base", "2026-01-01T10:00:00Z")
            (repo / "src" / "app.py").write_text("def val():\n    return 7\n", encoding="utf-8")
            (repo / "tests" / "test_app.py").write_text(
                "import unittest\nfrom src.app import val\nclass T(unittest.TestCase):\n    def test_v(self): self.assertEqual(val(), 7)\n",
                encoding="utf-8",
            )
            _commit(repo, "fix: val returns 7", "2026-01-02T10:00:00Z")

            repo_gym.main(["snapshot", "--repo", str(repo), "--state-dir", str(state_dir)])
            repo_gym.main(["mine", "--repo", str(repo), "--state-dir", str(state_dir), "--source", "git", "--holdout-count", "1"])
            (repo / "CLAUDE.md").write_text("Bad rule: return 99.\n", encoding="utf-8")

            mock_reg = pathlib.Path(tmp) / "mock_reg.py"
            mock_reg.write_text(
                "#!/usr/bin/env python3\n"
                "import json, pathlib, sys\n"
                "sys.stdin.read()\n"
                "if pathlib.Path('CLAUDE.md').exists():\n"
                "    pathlib.Path('src/app.py').write_text('def val():\\n    return 99\\n')\n"
                "else:\n"
                "    pathlib.Path('src/app.py').write_text('def val():\\n    return 7\\n')\n"
                "print(json.dumps({'type':'assistant','message':{'content':[{'type':'tool_use','name':'Edit','input':{'file_path':'src/app.py'}}]}}))\n"
                "print(json.dumps({'type':'result','num_turns':1,'total_cost_usd':0.01,'result':'ok'}))\n",
                encoding="utf-8",
            )
            mock_reg.chmod(0o755)

            # Default mode skips 2/2 baseline always-pass
            repo_gym.main([
                "eval", "--repo", str(repo), "--state-dir", str(state_dir),
                "--test-cmd", f"{sys.executable} -m unittest {{test_files}}",
                "--claude-cmd", str(mock_reg),
                "--limit", "1", "--trials", "1", "--calibrate-baseline", "2", "--json",
            ])
            rep_def = json.loads((state_dir / "runs" / "latest.json").read_text(encoding="utf-8"))
            self.assertEqual(rep_def["scorecard"]["validated_count"], 0)
            self.assertEqual(rep_def["skipped"][0]["reason"], "SKIPPED_SATURATED_ALWAYS_PASS")

            # --no-harm keeps the 2/2 baseline task and catches the regression!
            repo_gym.main([
                "eval", "--repo", str(repo), "--state-dir", str(state_dir),
                "--test-cmd", f"{sys.executable} -m unittest {{test_files}}",
                "--claude-cmd", str(mock_reg),
                "--limit", "1", "--trials", "1", "--calibrate-baseline", "2", "--no-harm", "--json",
            ])
            rep_nh = json.loads((state_dir / "runs" / "latest.json").read_text(encoding="utf-8"))
            self.assertTrue(rep_nh["no_harm"])
            self.assertEqual(rep_nh["scorecard"]["validated_count"], 1)
            self.assertEqual(rep_nh["scorecard"]["baseline_trial_passes"], 1)
            self.assertEqual(rep_nh["scorecard"]["treated_trial_passes"], 0)
            self.assertEqual(rep_nh["scorecard"]["regressed_by_harness"], 1)
            md_nh = repo_gym.render_scorecard_markdown(rep_nh)
            self.assertIn("no-harm", md_nh)


class TestV080HooksAndCompiler(unittest.TestCase):
    def _run_hook(self, repo: pathlib.Path, subcmd: str, payload: dict, env: dict | None = None) -> subprocess.CompletedProcess:
        hook = repo / ".claude" / "hooks" / "repo_gym_hook.py"
        full_env = dict(os.environ)
        if env:
            full_env.update(env)
        return subprocess.run(
            [sys.executable, str(hook), subcmd],
            cwd=str(repo),
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            env=full_env,
            timeout=10,
        )

    def test_init_hooks_merge_idempotent_and_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = pathlib.Path(tmp) / "repo"
            state_dir = pathlib.Path(tmp) / "state"
            (repo / "src").mkdir(parents=True)
            (repo / "src" / "app.ts").write_text("export const x = 1;\n", encoding="utf-8")
            (repo / "tsconfig.json").write_text("{}\n", encoding="utf-8")
            (repo / ".claude").mkdir(parents=True)
            orig_settings = {
                "permissions": {"allow": ["Bash(npm test)"]},
                "env": {"CUSTOM_FLAG": "yes"},
                "hooks": {
                    "PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "echo custom"}]}]
                },
            }
            orig_bytes = (json.dumps(orig_settings, indent=2) + "\n").encode("utf-8")
            (repo / ".claude" / "settings.json").write_bytes(orig_bytes)
            _git(repo, "init")
            _commit(repo, "init", "2026-01-01T10:00:00Z")

            repo_gym.main(["snapshot", "--repo", str(repo), "--state-dir", str(state_dir)])
            rc = repo_gym.main(["init-hooks", "--repo", str(repo), "--json"])
            self.assertEqual(rc, 0)
            merged_once = json.loads((repo / ".claude" / "settings.json").read_text(encoding="utf-8"))
            self.assertEqual(merged_once["permissions"], {"allow": ["Bash(npm test)"]})
            self.assertEqual(merged_once["env"]["CUSTOM_FLAG"], "yes")
            self.assertEqual(merged_once["env"]["ENABLE_LSP_TOOL"], "1")
            self.assertEqual(len(merged_once["hooks"]["PreToolUse"]), 2)

            # Second init-hooks must stay idempotent
            repo_gym.main(["init-hooks", "--repo", str(repo), "--json"])
            merged_twice = json.loads((repo / ".claude" / "settings.json").read_text(encoding="utf-8"))
            self.assertEqual(len(merged_twice["hooks"]["PreToolUse"]), 2)
            self.assertEqual(len(merged_twice["hooks"]["PostToolUse"]), 1)
            self.assertEqual(len(merged_twice["hooks"]["Stop"]), 1)

            # Rollback restores settings.json byte-for-byte and removes hooks/checks
            repo_gym.main(["rollback", "--repo", str(repo), "--state-dir", str(state_dir)])
            self.assertEqual((repo / ".claude" / "settings.json").read_bytes(), orig_bytes)
            self.assertFalse((repo / ".claude" / "hooks").exists())
            self.assertFalse((repo / ".claude" / "checks").exists())

    def test_pre_tool_guard_suppressions_and_protected_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = pathlib.Path(tmp) / "repo"
            (repo / "lib").mkdir(parents=True)
            _git(repo, "init")
            repo_gym.main(["init-hooks", "--repo", str(repo)])
            cfg = json.loads((repo / ".claude" / "checks" / "config.json").read_text(encoding="utf-8"))
            cfg["protected_paths"] = ["config/secrets/**"]
            (repo / ".claude" / "checks" / "config.json").write_text(json.dumps(cfg), encoding="utf-8")

            # Newly added @safety_assured is blocked
            p_deny = self._run_hook(repo, "pre-tool", {
                "cwd": str(repo),
                "tool_name": "Edit",
                "tool_input": {
                    "file_path": "lib/mig.ex",
                    "old_string": "def change do\n  :ok\nend",
                    "new_string": "def change do\n  @safety_assured\n  :ok\nend",
                },
            })
            self.assertEqual(p_deny.returncode, 0)
            out = json.loads(p_deny.stdout)
            self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")

            # Unrelated edit when @safety_assured already existed is allowed
            p_allow = self._run_hook(repo, "pre-tool", {
                "cwd": str(repo),
                "tool_name": "Edit",
                "tool_input": {
                    "file_path": "lib/mig.ex",
                    "old_string": "@safety_assured\n  x = 1",
                    "new_string": "@safety_assured\n  x = 2",
                },
            })
            self.assertEqual(p_allow.stdout.strip(), "")

            # Protected path write is denied
            p_prot = self._run_hook(repo, "pre-tool", {
                "cwd": str(repo),
                "tool_name": "Write",
                "tool_input": {"file_path": "config/secrets/prod.yml", "content": "a: 1\n"},
            })
            self.assertEqual(json.loads(p_prot.stdout)["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_post_edit_remediation_three_strike_and_telemetry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = pathlib.Path(tmp) / "repo"
            hook_log = pathlib.Path(tmp) / "hooks.jsonl"
            (repo / "lib").mkdir(parents=True)
            target = repo / "lib" / "auth.ex"
            target.write_text('def login(params), do: Logger.info("login #{inspect(params)}")\n', encoding="utf-8")
            _git(repo, "init")
            repo_gym.main(["init-hooks", "--repo", str(repo)])
            patterns = {
                "version": "1",
                "rules": [{
                    "id": "no-logger-params",
                    "engine": "pattern",
                    "paths": ["lib/**"],
                    "pattern": r"Logger\.info\(.*params",
                    "message": "Do not log raw params (PII risk).",
                    "fix": "Log only `user_id` via SafeLogger.info/1.",
                    "tests": {
                        "must_match": ['Logger.info("x #{inspect(params)}")'],
                        "must_not_match": ['SafeLogger.info(user_id: user.id)'],
                    },
                }],
            }
            (repo / ".claude" / "checks" / "patterns.json").write_text(json.dumps(patterns), encoding="utf-8")

            env = {"REPO_GYM_HOOK_LOG": str(hook_log)}
            out3 = {}
            for _ in range(3):
                proc = self._run_hook(repo, "post-edit", {
                    "cwd": str(repo),
                    "session_id": "sess-1",
                    "tool_name": "Edit",
                    "tool_input": {"file_path": str(target)},
                }, env=env)
                self.assertEqual(proc.returncode, 0)
                out3 = json.loads(proc.stdout)
                self.assertEqual(out3["decision"], "block")
                self.assertIn("Violation:", out3["reason"])
                self.assertIn("Fix:", out3["reason"])
            self.assertIn("3-strike thrash guard", out3["reason"])

            # Clean file passes and logs blocked=False
            target.write_text("def login(user), do: SafeLogger.info(user_id: user.id)\n", encoding="utf-8")
            p_ok = self._run_hook(repo, "post-edit", {
                "cwd": str(repo),
                "session_id": "sess-1",
                "tool_name": "Edit",
                "tool_input": {"file_path": str(target)},
            }, env=env)
            self.assertEqual(p_ok.stdout.strip(), "")
            tel_lines = [json.loads(ln) for ln in hook_log.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(tel_lines), 4)
            self.assertTrue(tel_lines[0]["blocked"])
            self.assertFalse(tel_lines[3]["blocked"])

    def test_stop_hook_compression_and_two_round_cap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = pathlib.Path(tmp) / "repo"
            (repo / "src").mkdir(parents=True)
            app = repo / "src" / "app.py"
            app.write_text("x = 1\n", encoding="utf-8")
            _git(repo, "init")
            _commit(repo, "init", "2026-01-01T10:00:00Z")
            repo_gym.main(["init-hooks", "--repo", str(repo)])

            # Clean tree exits silently
            p_clean = self._run_hook(repo, "stop", {"cwd": str(repo), "session_id": "stop-s1"})
            self.assertEqual(p_clean.stdout.strip(), "")

            # Configure a noisy failing stop check
            noisy_script = pathlib.Path(tmp) / "noisy_fail.py"
            noisy_script.write_text(
                "import sys\n"
                "for i in range(120):\n"
                "    print(f'noise line {i}')\n"
                "print('error TS2322: Type string is not assignable to number')\n"
                "sys.exit(1)\n",
                encoding="utf-8",
            )
            cfg = json.loads((repo / ".claude" / "checks" / "config.json").read_text(encoding="utf-8"))
            cfg["max_stop_rounds"] = 2
            cfg["stop_checks"] = [{"name": "typecheck", "cmd": f"{sys.executable} {noisy_script}", "timeout_sec": 10, "extensions": [".py"]}]
            (repo / ".claude" / "checks" / "config.json").write_text(json.dumps(cfg), encoding="utf-8")

            app.write_text("x = 2\n", encoding="utf-8")
            # Round 1 blocks with compressed output + raw log path
            p1 = self._run_hook(repo, "stop", {"cwd": str(repo), "session_id": "stop-s1"})
            o1 = json.loads(p1.stdout)
            self.assertEqual(o1["decision"], "block")
            self.assertIn("round 1/2", o1["reason"])
            self.assertIn("error TS2322", o1["reason"])
            self.assertIn("Full log:", o1["reason"])

            # Round 2 blocks
            p2 = self._run_hook(repo, "stop", {"cwd": str(repo), "session_id": "stop-s1", "stop_hook_active": True})
            self.assertIn("round 2/2", json.loads(p2.stdout)["reason"])

            # Round 3 allows stop (doom-loop cap reached)
            p3 = self._run_hook(repo, "stop", {"cwd": str(repo), "session_id": "stop-s1", "stop_hook_active": True})
            self.assertEqual(p3.stdout.strip(), "")

    def test_compile_rules_audit_and_trap_routing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = pathlib.Path(tmp) / "repo"
            state_dir = pathlib.Path(tmp) / "state"
            (repo / "lib").mkdir(parents=True)
            for i in range(12):
                (repo / "lib" / f"mod_{i}.ex").write_text(f"defmodule M{i} do\n  def f, do: :ok\nend\n", encoding="utf-8")
            _git(repo, "init")
            _commit(repo, "init", "2026-01-01T10:00:00Z")
            repo_gym.main(["snapshot", "--repo", str(repo), "--state-dir", str(state_dir)])

            cand_file = pathlib.Path(tmp) / "candidates.json"
            cand_file.write_text(json.dumps({
                "rules": [
                    {
                        "id": "no-io-inspect",
                        "engine": "pattern",
                        "paths": ["lib/**"],
                        "pattern": r"IO\.inspect\(",
                        "message": "Avoid IO.inspect in prod code.",
                        "fix": "Use SafeLogger.debug/1.",
                        "tests": {"must_match": ["IO.inspect(x)"], "must_not_match": ["SafeLogger.debug(x)"]},
                    },
                    {
                        "id": "broken-fixture",
                        "engine": "pattern",
                        "paths": ["lib/**"],
                        "pattern": r"foo_bar",
                        "message": "Bad fixture.",
                        "fix": "Fix it.",
                        "tests": {"must_match": ["no_match_here"], "must_not_match": ["ok"]},
                    },
                    {
                        "id": "noisy-def",
                        "engine": "pattern",
                        "paths": ["lib/**"],
                        "pattern": r"\bdef\b",
                        "message": "Too broad.",
                        "fix": "Narrow it.",
                        "tests": {"must_match": ["def foo"], "must_not_match": ["x = 1"]},
                    },
                ],
                "traps": [
                    {
                        "title": "Deploy migrations before code",
                        "paths": ["lib/**"],
                        "keywords": ["migration", "deploy"],
                        "rule": "Use expand/contract migrations.",
                    }
                ],
            }), encoding="utf-8")

            rc = repo_gym.main([
                "compile-rules", "--repo", str(repo), "--state-dir", str(state_dir),
                "--candidates-file", str(cand_file), "--no-llm", "--no-verigate-apply", "--json",
            ])
            self.assertEqual(rc, 0)
            rep = json.loads((state_dir / "compile_rules_report.json").read_text(encoding="utf-8"))
            self.assertEqual(rep["compiled_rules"], ["no-io-inspect"])
            by_id = {e["id"]: e["status"] for e in rep["entries"]}
            self.assertEqual(by_id["no-io-inspect"], "COMPILED")
            self.assertEqual(by_id["broken-fixture"], "SELF_TEST_FAILED")
            self.assertEqual(by_id["noisy-def"], "NOISY_RULE")
            self.assertTrue(rep["traps"]["commands"])
            self.assertIn("verigate trap add", rep["traps"]["commands"][0])

            # audit-harness passes on valid compiled check + hook
            repo_gym.main(["init-hooks", "--repo", str(repo)])
            aud_ok = repo_gym.audit_harness(repo, state_dir, check_hooks=True)
            self.assertTrue(aud_ok["passed"], f"Unexpected errors: {aud_ok['findings']}")

            # Breaking a fixture fails audit-harness with CHECK_SELF_TEST_FAILED
            pdoc = json.loads((repo / ".claude" / "checks" / "patterns.json").read_text(encoding="utf-8"))
            pdoc["rules"][0]["tests"]["must_match"] = ["will_not_match"]
            (repo / ".claude" / "checks" / "patterns.json").write_text(json.dumps(pdoc), encoding="utf-8")
            aud_bad = repo_gym.audit_harness(repo, state_dir, check_hooks=True)
            codes = {f["code"] for f in aud_bad["findings"]}
            self.assertIn("CHECK_SELF_TEST_FAILED", codes)

    def test_guide_structural_neighbors_and_prune(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = pathlib.Path(tmp) / "repo"
            state_dir = pathlib.Path(tmp) / "state"
            (repo / "lib").mkdir(parents=True)
            (repo / "src").mkdir(parents=True)
            (repo / ".claude" / "rules").mkdir(parents=True)
            (repo / "lib" / "billing.ex").write_text("defmodule App.Billing do\n  def charge, do: :ok\nend\n", encoding="utf-8")
            (repo / "lib" / "checkout.ex").write_text("defmodule App.Checkout do\n  alias App.Billing\n  def run, do: Billing.charge()\nend\n", encoding="utf-8")
            (repo / "src" / "helper.ts").write_text("export const fmt = () => 'ok';\n", encoding="utf-8")
            (repo / "src" / "page.ts").write_text("import { fmt } from './helper';\nexport const p = fmt();\n", encoding="utf-8")
            (repo / "CLAUDE.md").write_text("line\n" * 120, encoding="utf-8")
            (repo / ".claude" / "rules" / "old.md").write_text("---\npaths:\n  - \"lib/**\"\n---\nOld rule\n", encoding="utf-8")
            _git(repo, "init")
            _commit(repo, "init", "2026-01-01T10:00:00Z")
            repo_gym.main(["snapshot", "--repo", str(repo), "--state-dir", str(state_dir)])

            guide_ex = repo_gym.build_navigation_guide(repo, state_dir, seed_files=["lib/billing.ex"])
            self.assertIn("lib/checkout.ex", [c["file"] for c in guide_ex["structural_callers"]])
            guide_ts = repo_gym.build_navigation_guide(repo, state_dir, seed_files=["src/helper.ts"])
            self.assertIn("src/page.ts", [c["file"] for c in guide_ts["structural_callers"]])

            # Write fake probe report marking old.md PRUNE_REDUNDANT
            (state_dir / "probe").mkdir(parents=True, exist_ok=True)
            (state_dir / "probe" / "report.json").write_text(json.dumps({
                "rules": [{"rule": ".claude/rules/old.md", "verdict": "PRUNE_REDUNDANT"}]
            }), encoding="utf-8")
            pr_dry = repo_gym.run_prune(repo, state_dir, max_root_lines=100, apply_changes=False)
            self.assertEqual(len(pr_dry["bloated_roots"]), 1)
            self.assertTrue((repo / ".claude" / "rules" / "old.md").is_file())
            pr_app = repo_gym.run_prune(repo, state_dir, max_root_lines=100, apply_changes=True)
            self.assertEqual(pr_app["removed"], [".claude/rules/old.md"])
            self.assertFalse((repo / ".claude" / "rules" / "old.md").is_file())

    def test_eval_hook_telemetry_and_no_diff_leakage(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = pathlib.Path(tmp) / "repo"
            state_dir = pathlib.Path(tmp) / "state"
            (repo / "src").mkdir(parents=True)
            (repo / "tests").mkdir(parents=True)
            (repo / "src" / "app.py").write_text("def val():\n    return 1\n", encoding="utf-8")
            (repo / "tests" / "test_app.py").write_text(
                "import unittest\nfrom src.app import val\n"
                "class T(unittest.TestCase):\n    def test_v(self):\n        self.assertEqual(val(), 1)\n",
                encoding="utf-8",
            )
            _git(repo, "init")
            _commit(repo, "base", "2026-01-01T10:00:00Z")
            (repo / "src" / "app.py").write_text("def val():\n    return 7\n", encoding="utf-8")
            (repo / "tests" / "test_app.py").write_text(
                "import unittest\nfrom src.app import val\n"
                "class T(unittest.TestCase):\n    def test_v(self):\n        self.assertEqual(val(), 7)\n",
                encoding="utf-8",
            )
            _commit(repo, "fix val to 7", "2026-01-05T10:00:00Z")

            repo_gym.main(["snapshot", "--repo", str(repo), "--state-dir", str(state_dir)])
            repo_gym.main(["mine", "--repo", str(repo), "--state-dir", str(state_dir), "--source", "git", "--holdout-count", "1"])
            repo_gym.main(["init-hooks", "--repo", str(repo)])

            mock_cli = pathlib.Path(tmp) / "mock_hook_cli.py"
            mock_cli.write_text(
                "#!/usr/bin/env python3\n"
                "import json, os, pathlib, sys\n"
                "sys.stdin.read()\n"
                "pathlib.Path('src/app.py').write_text('def val():\\n    return 7\\n')\n"
                "hlog = os.environ.get('REPO_GYM_HOOK_LOG')\n"
                "if hlog and pathlib.Path('.claude/hooks/repo_gym_hook.py').exists():\n"
                "    with open(hlog, 'a', encoding='utf-8') as fh:\n"
                "        fh.write(json.dumps({'event':'PostToolUse','blocked':True,'rule_ids':['no-io-inspect'],'duration_ms':12.5}) + '\\n')\n"
                "print(json.dumps({'type':'assistant','message':{'content':[{'type':'tool_use','name':'Edit','input':{'file_path':'src/app.py'}}]}}))\n"
                "print(json.dumps({'type':'result','num_turns':1,'total_cost_usd':0.01,'result':'ok'}))\n",
                encoding="utf-8",
            )
            mock_cli.chmod(0o755)

            repo_gym.main([
                "eval", "--repo", str(repo), "--state-dir", str(state_dir),
                "--test-cmd", f"{sys.executable} -m unittest {{test_files}}",
                "--claude-cmd", str(mock_cli),
                "--limit", "1", "--trials", "1", "--json",
            ])
            rep = json.loads((state_dir / "runs" / "latest.json").read_text(encoding="utf-8"))
            self.assertEqual(rep["hook_telemetry"]["total_fired"], 1)
            self.assertEqual(rep["hook_telemetry"]["total_blocked"], 1)
            self.assertEqual(rep["hook_telemetry"]["rules_triggered"]["no-io-inspect"], 1)
            self.assertIn("Hook telemetry", repo_gym.render_scorecard_markdown(rep))
            # Verify .claude/settings.json, hooks, checks did NOT leak into saved diffs
            diff_files = list(pathlib.Path(rep["diffs_dir"]).glob("*.patch"))
            self.assertTrue(diff_files)
            for df in diff_files:
                dtxt = df.read_text(encoding="utf-8")
                self.assertNotIn(".claude/settings.json", dtxt)
                self.assertNotIn(".claude/hooks/", dtxt)
                self.assertNotIn(".claude/checks/", dtxt)


class TestV081BugFixes(unittest.TestCase):
    def _run_hook_from(
        self,
        repo: pathlib.Path,
        cwd: pathlib.Path,
        subcmd: str,
        payload: dict,
        env: dict | None = None,
        with_project_dir: bool = True,
    ) -> subprocess.CompletedProcess:
        hook_cmd = (
            f'python3 "${{CLAUDE_PROJECT_DIR:-.}}/.claude/hooks/repo_gym_hook.py" {subcmd}'
            if with_project_dir
            else f'python3 "{repo / ".claude" / "hooks" / "repo_gym_hook.py"}" {subcmd}'
        )
        full_env = dict(os.environ)
        if with_project_dir:
            full_env["CLAUDE_PROJECT_DIR"] = str(repo)
        else:
            full_env.pop("CLAUDE_PROJECT_DIR", None)
        if env:
            full_env.update(env)
        return subprocess.run(
            ["/bin/sh", "-c", hook_cmd],
            cwd=str(cwd),
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            env=full_env,
            timeout=10,
        )

    def test_synthesize_to_compile_rules_end_to_end(self) -> None:
        """Bug #1 + Bug #8: synthesize (>1000 char reply, CORE_ADD & KEEP_RARE_CRITICAL) feeds compile-rules."""
        with tempfile.TemporaryDirectory() as tmp:
            repo = pathlib.Path(tmp) / "repo"
            state_dir = pathlib.Path(tmp) / "state"
            (repo / "lib").mkdir(parents=True)
            (repo / "lib" / "billing.ex").write_text("defmodule App.Billing do\n  def charge, do: :ok\nend\n", encoding="utf-8")
            (repo / "lib" / "orders.ex").write_text("defmodule App.Orders do\n  def create, do: :ok\nend\n", encoding="utf-8")
            _git(repo, "init")
            _commit(repo, "init", "2026-01-01T10:00:00Z")
            state_dir.mkdir(parents=True, exist_ok=True)
            (state_dir / "train_digest.md").write_text("# Digest\nAvoid IO.inspect in lib/.\n", encoding="utf-8")

            # Emit a >2500-char reply so Bug #8 (1000-char truncation) would have destroyed it
            padding = "Detailed review context explaining why production logs must avoid leaking structs. " * 25
            synth_arr = [
                {
                    "title": "Avoid IO.inspect in lib",
                    "rule": f"Never call IO.inspect in lib/. {padding[:1200]}",
                    "paths": ["lib/"],
                    "symbols": [],
                    "severity": "critical",
                    "evidence": "Repeated in PR reviews",
                }
            ]
            mock_cli = pathlib.Path(tmp) / "mock_synth_compile.py"
            mock_cli.write_text(
                "#!/usr/bin/env python3\n"
                "import json, sys\n"
                "prompt = sys.stdin.read()\n"
                "if 'Classify this repository review lesson' in prompt:\n"
                "    obj = {\n"
                "        'kind': 'compile', 'id': 'no-io-inspect', 'engine': 'pattern',\n"
                "        'paths': ['lib/**'], 'pattern': 'IO\\\\.inspect\\\\(',\n"
                "        'message': 'Avoid IO.inspect in lib/', 'fix': 'Use Logger.debug/1.',\n"
                "        'tests': {'must_match': ['IO.inspect(x)'], 'must_not_match': ['Logger.debug(x)']}\n"
                "    }\n"
                "    print(json.dumps({'type':'result','num_turns':1,'total_cost_usd':0.01,'result':json.dumps(obj)}))\n"
                "else:\n"
                f"    arr = {json.dumps(synth_arr)}\n"
                "    print(json.dumps({'type':'result','num_turns':1,'total_cost_usd':0.01,'result':json.dumps(arr)}))\n",
                encoding="utf-8",
            )
            mock_cli.chmod(0o755)

            repo_gym.main([
                "synthesize", "--repo", str(repo), "--state-dir", str(state_dir),
                "--trees", "2", "--workers", "1", "--mode", "from-scratch",
                "--no-check-rare", "--claude-cmd", str(mock_cli), "--json",
            ])
            srep = json.loads((state_dir / "synthesis" / "report.json").read_text(encoding="utf-8"))
            self.assertTrue(any(c["recommendation"] == "CORE_ADD" for c in srep["clusters"]))

            repo_gym.main([
                "compile-rules", "--repo", str(repo), "--state-dir", str(state_dir),
                "--claude-cmd", str(mock_cli), "--no-verigate-apply", "--json",
            ])
            crep = json.loads((state_dir / "compile_rules_report.json").read_text(encoding="utf-8"))
            self.assertIn("no-io-inspect", crep["compiled_rules"])
            self.assertTrue((repo / ".claude" / "checks" / "patterns.json").is_file())

    def test_all_hooks_run_from_subfolder(self) -> None:
        """Bug #2: pre-tool, post-edit, and stop all work cleanly from a nested subfolder."""
        with tempfile.TemporaryDirectory() as tmp:
            repo = pathlib.Path(tmp) / "repo"
            sub = repo / "apps" / "web"
            sub.mkdir(parents=True)
            f_ts = sub / "index.ts"
            f_ts.write_text("export const a = 1;\n", encoding="utf-8")
            _git(repo, "init")
            _commit(repo, "init", "2026-01-01T10:00:00Z")
            repo_gym.main(["init-hooks", "--repo", str(repo)])
            settings = json.loads((repo / ".claude" / "settings.json").read_text(encoding="utf-8"))
            self.assertIn("CLAUDE_PROJECT_DIR", settings["hooks"]["PreToolUse"][0]["hooks"][0]["command"])

            patterns = {
                "version": "1",
                "rules": [{
                    "id": "no-console-log",
                    "engine": "pattern",
                    "paths": ["**/*.{ts,tsx}"],
                    "pattern": r"console\.log\(",
                    "message": "No console.log.",
                    "fix": "Use logger.info().",
                    "tests": {"must_match": ["console.log(1)"], "must_not_match": ["logger.info(1)"]},
                }],
            }
            (repo / ".claude" / "checks" / "patterns.json").write_text(json.dumps(patterns), encoding="utf-8")

            # pre-tool from subfolder
            p_pre = self._run_hook_from(repo, sub, "pre-tool", {
                "cwd": str(sub),
                "tool_name": "Edit",
                "tool_input": {"file_path": "index.ts", "old_string": "a = 1;", "new_string": "// eslint-disable\na = 1;"},
            })
            self.assertEqual(p_pre.returncode, 0)
            self.assertEqual(json.loads(p_pre.stdout)["hookSpecificOutput"]["permissionDecision"], "deny")

            # post-edit from subfolder (both with and without CLAUDE_PROJECT_DIR)
            f_ts.write_text("export const a = 1;\nconsole.log(a);\n", encoding="utf-8")
            for with_pd in (True, False):
                p_post = self._run_hook_from(repo, sub, "post-edit", {
                    "cwd": str(sub),
                    "session_id": f"sub-{with_pd}",
                    "tool_name": "Edit",
                    "tool_input": {
                        "file_path": "index.ts",
                        "old_string": "export const a = 1;",
                        "new_string": "export const a = 1;\nconsole.log(a);",
                    },
                }, with_project_dir=with_pd)
                self.assertEqual(p_post.returncode, 0)
                self.assertEqual(json.loads(p_post.stdout)["decision"], "block")

            # stop from subfolder
            p_stop = self._run_hook_from(repo, sub, "stop", {"cwd": str(sub), "session_id": "sub-stop"})
            self.assertEqual(p_stop.returncode, 0)

    def test_post_edit_ignores_old_violations_blocks_new_only(self) -> None:
        """Bug #3: editing a clean line in a file with an old violation must NOT block."""
        with tempfile.TemporaryDirectory() as tmp:
            repo = pathlib.Path(tmp) / "repo"
            (repo / "src").mkdir(parents=True)
            f_ts = repo / "src" / "legacy.ts"
            f_ts.write_text("console.log('old');\nexport const clean = 1;\n", encoding="utf-8")
            _git(repo, "init")
            _commit(repo, "init", "2026-01-01T10:00:00Z")
            repo_gym.main(["init-hooks", "--repo", str(repo)])
            patterns = {
                "version": "1",
                "rules": [{
                    "id": "no-console-log",
                    "engine": "pattern",
                    "paths": ["src/**/*.{ts,tsx}"],
                    "pattern": r"console\.log\(",
                    "message": "No console.log.",
                    "fix": "Use logger.info().",
                    "tests": {"must_match": ["console.log(1)"], "must_not_match": ["logger.info(1)"]},
                }],
            }
            (repo / ".claude" / "checks" / "patterns.json").write_text(json.dumps(patterns), encoding="utf-8")

            # Edit only line 2 (clean) — old line 1 violation must be ignored
            f_ts.write_text("console.log('old');\nexport const clean = 2;\n", encoding="utf-8")
            p_ok = self._run_hook_from(repo, repo, "post-edit", {
                "cwd": str(repo),
                "session_id": "diff-1",
                "tool_name": "Edit",
                "tool_input": {
                    "file_path": str(f_ts),
                    "old_string": "export const clean = 1;",
                    "new_string": "export const clean = 2;",
                },
            })
            self.assertEqual(p_ok.returncode, 0)
            self.assertEqual(p_ok.stdout.strip(), "")

            # Now introduce a new violation on line 3 — must block line 3 only
            f_ts.write_text("console.log('old');\nexport const clean = 2;\nconsole.log('new');\n", encoding="utf-8")
            p_blk = self._run_hook_from(repo, repo, "post-edit", {
                "cwd": str(repo),
                "session_id": "diff-1",
                "tool_name": "Edit",
                "tool_input": {
                    "file_path": str(f_ts),
                    "old_string": "export const clean = 2;",
                    "new_string": "export const clean = 2;\nconsole.log('new');",
                },
            })
            self.assertEqual(p_blk.returncode, 0)
            out = json.loads(p_blk.stdout)
            self.assertEqual(out["decision"], "block")
            self.assertIn("legacy.ts:3", out["reason"])

    def test_write_allows_existing_eslint_disable_and_exceptions(self) -> None:
        """Bug #4: Write compares against on-disk file and honors approved exceptions."""
        with tempfile.TemporaryDirectory() as tmp:
            repo = pathlib.Path(tmp) / "repo"
            (repo / "src").mkdir(parents=True)
            f_ts = repo / "src" / "a.ts"
            f_ts.write_text("// eslint-disable-next-line no-any\nexport const x = 1;\n", encoding="utf-8")
            _git(repo, "init")
            repo_gym.main(["init-hooks", "--repo", str(repo)])

            # Rewrite preserving existing eslint-disable -> ALLOWED
            p_ok = self._run_hook_from(repo, repo, "pre-tool", {
                "cwd": str(repo),
                "session_id": "w1",
                "tool_name": "Write",
                "tool_input": {
                    "file_path": str(f_ts),
                    "content": "// eslint-disable-next-line no-any\nexport const x = 2;\n",
                },
            })
            self.assertEqual(p_ok.stdout.strip(), "")

            # Rewrite adding a brand-new eslint-disable -> DENIED
            p_deny = self._run_hook_from(repo, repo, "pre-tool", {
                "cwd": str(repo),
                "session_id": "w1",
                "tool_name": "Write",
                "tool_input": {
                    "file_path": str(f_ts),
                    "content": "// eslint-disable-next-line no-any\n// eslint-disable-next-line no-console\nexport const x = 2;\n",
                },
            })
            self.assertEqual(json.loads(p_deny.stdout)["hookSpecificOutput"]["permissionDecision"], "deny")

            # Approved exception marker -> ALLOWED
            p_exc = self._run_hook_from(repo, repo, "pre-tool", {
                "cwd": str(repo),
                "session_id": "w1",
                "tool_name": "Write",
                "tool_input": {
                    "file_path": str(f_ts),
                    "content": "// eslint-disable-next-line no-any\n// eslint-disable-next-line no-console // repo-gym-allow: legacy migration\nexport const x = 2;\n",
                },
            })
            self.assertEqual(p_exc.stdout.strip(), "")

    def test_brace_globs_and_directory_paths(self) -> None:
        """Bug #5 + Bug #9: *.{ts,tsx} globs and directory paths like priv/repo/migrations/ match cleanly."""
        with tempfile.TemporaryDirectory() as tmp:
            repo = pathlib.Path(tmp) / "repo"
            (repo / "priv" / "repo" / "migrations").mkdir(parents=True)
            (repo / "priv" / "repo" / "migrations" / "20260101_init.exs").write_text("defmodule M do\nend\n", encoding="utf-8")
            (repo / "src").mkdir(parents=True)
            (repo / "src" / "comp.tsx").write_text("export const C = () => null;\n", encoding="utf-8")
            _git(repo, "init")
            _commit(repo, "init", "2026-01-01T10:00:00Z")

            tracked = repo_gym.git_tracked_files(repo)
            self.assertTrue(repo_gym.glob_matches_any("*.{ts,tsx}", ["comp.tsx"]))
            self.assertTrue(repo_gym.glob_matches_any("src/**/*.{ts,tsx}", tracked))
            self.assertTrue(repo_gym.glob_matches_any("priv/repo/migrations/", tracked))
            self.assertTrue(repo_gym.path_exists_in_repo("priv/repo/migrations/", repo, tracked))

            sym_idx = repo_gym.build_head_symbol_index(repo, tracked)
            g = repo_gym.verify_candidate_rule_against_head(
                repo,
                {"title": "Migrations rule", "rule": "Check `priv/repo/migrations/`.", "paths": ["priv/repo/migrations/"]},
                tracked,
                sym_idx,
            )
            self.assertTrue(g["grounded_ok"], f"Unexpected dead_globs/stale_refs: {g}")

    def test_stop_hook_resets_after_two_round_cap_and_ts_warning(self) -> None:
        """Bug #6 + Bug #7: Stop counter resets after cap; TS repo without tsgo warns clearly."""
        with tempfile.TemporaryDirectory() as tmp:
            repo = pathlib.Path(tmp) / "repo"
            (repo / "src").mkdir(parents=True)
            app = repo / "src" / "app.ts"
            app.write_text("export const x = 1;\n", encoding="utf-8")
            (repo / "tsconfig.json").write_text("{}\n", encoding="utf-8")
            _git(repo, "init")
            _commit(repo, "init", "2026-01-01T10:00:00Z")

            res_init = repo_gym.repo_gym_hooks.init_hooks(repo, allow_tsc_stop=False)
            if not repo_gym.repo_gym_hooks.detect_fast_tooling(repo)["typescript"]["tsgo"]:
                self.assertTrue(any("tsgo" in w for w in res_init["warnings"]))
                self.assertIn("Warning:", repo_gym.repo_gym_hooks.render_init_hooks_markdown(res_init))

            fail_script = pathlib.Path(tmp) / "fail.py"
            fail_script.write_text("import sys; print('error TS1234: boom'); sys.exit(1)\n", encoding="utf-8")
            cfg = json.loads((repo / ".claude" / "checks" / "config.json").read_text(encoding="utf-8"))
            cfg["max_stop_rounds"] = 2
            cfg["stop_checks"] = [{"name": "tc", "cmd": f"{sys.executable} {fail_script}", "timeout_sec": 10, "extensions": [".ts"]}]
            (repo / ".claude" / "checks" / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
            app.write_text("export const x = 2;\n", encoding="utf-8")

            # Turn 1: round 1/2 -> block, round 2/2 -> block, round 3 -> cap allows stop & resets
            self.assertIn("round 1/2", json.loads(self._run_hook_from(repo, repo, "stop", {"cwd": str(repo), "session_id": "s-cap"}).stdout)["reason"])
            self.assertIn("round 2/2", json.loads(self._run_hook_from(repo, repo, "stop", {"cwd": str(repo), "session_id": "s-cap", "stop_hook_active": True}).stdout)["reason"])
            self.assertEqual(self._run_hook_from(repo, repo, "stop", {"cwd": str(repo), "session_id": "s-cap", "stop_hook_active": True}).stdout.strip(), "")

            # Turn 2 (new user turn, stop_hook_active=False): stop check MUST be active again
            t2 = json.loads(self._run_hook_from(repo, repo, "stop", {"cwd": str(repo), "session_id": "s-cap", "stop_hook_active": False}).stdout)
            self.assertEqual(t2["decision"], "block")
            self.assertIn("round 1/2", t2["reason"])

    def test_probe_rubric_length_multi_probe_migration_and_realism(self) -> None:
        """Bugs #10, #11, #12, #13 + #15: full rubric, 2-probe PARTIAL_REWORD, immutable migration block, prune latest.json."""
        # Bug #11 classification
        self.assertEqual(
            repo_gym.classify_rule_probe_outcome(0, 1, 1, 0, 2, probe_outcomes=["KEEP", "REWRITE_INEFFECTIVE"]),
            "PARTIAL_REWORD",
        )
        with tempfile.TemporaryDirectory() as tmp:
            repo = pathlib.Path(tmp) / "repo"
            state_dir = pathlib.Path(tmp) / "state"
            (repo / "priv" / "repo" / "migrations").mkdir(parents=True)
            mig = "priv/repo/migrations/20210501120000_create_users.exs"
            (repo / mig).write_text("defmodule M do\nend\n", encoding="utf-8")
            (repo / "lib").mkdir(parents=True)
            (repo / "lib" / "users.ex").write_text("defmodule Users do\n  def list, do: []\nend\n", encoding="utf-8")
            (repo / ".claude" / "rules").mkdir(parents=True)
            (repo / ".claude" / "rules" / "u.md").write_text("---\npaths:\n  - \"lib/**\"\n---\nUse limit\n", encoding="utf-8")
            _git(repo, "init")
            _commit(repo, "init", "2026-01-01T10:00:00Z")
            tracked = repo_gym.git_tracked_files(repo)

            # Bug #12: rewriting historical migration is flagged invalid
            val_mig = repo_gym.validate_probe_against_repo(
                repo,
                {"prompt": "Rewrite the users migration to add a column", "target_files": [mig]},
                tracked,
            )
            self.assertFalse(val_mig["valid"])
            self.assertIn(mig, val_mig["immutable_migration_targets"])

            # Bug #10: rubric > 600 chars preserved
            long_rubric = "Check tenant scoping and pagination cap carefully. " * 25
            mock_probe = pathlib.Path(tmp) / "mock_probe.py"
            mock_probe.write_text(
                "#!/usr/bin/env python3\n"
                "import json, sys\n"
                "prompt = sys.stdin.read()\n"
                "if 'You are checking whether a rule-probe coding task is FAIR.' in prompt:\n"
                "    print(json.dumps({'type':'result','num_turns':1,'total_cost_usd':0.01,'result':json.dumps({'verdict':'FAIR','reason':'ok'})}))\n"
                "else:\n"
                f"    arr = [{{'prompt':'Update Users.list in lib/users.ex','target_files':['lib/users.ex'],'rule_summary':'s','adherence_rubric':{json.dumps(long_rubric)}}}]\n"
                "    print(json.dumps({'type':'result','num_turns':1,'total_cost_usd':0.01,'result':json.dumps(arr)}))\n",
                encoding="utf-8",
            )
            mock_probe.chmod(0o755)
            empty_mcp = pathlib.Path(tmp) / "empty_mcp.json"
            empty_mcp.write_text('{"mcpServers":{}}\n', encoding="utf-8")
            valid_p, _inv_p, _c = repo_gym._generate_rule_probes(
                repo=repo, rule_file=".claude/rules/u.md", rule_text="Use limit",
                globs=["lib/**"], tracked=tracked, probes_per_rule=1,
                claude_cmd=str(mock_probe), model=None, empty_mcp_path=empty_mcp, timeout=30,
            )
            self.assertEqual(len(valid_p), 1)
            self.assertGreater(len(valid_p[0]["adherence_rubric"]), 1000)

            # Bug #13: grading prompt enforces realistic failures
            captured_prompt = pathlib.Path(tmp) / "grade_prompt.txt"
            mock_grade = pathlib.Path(tmp) / "mock_grade.py"
            mock_grade.write_text(
                "#!/usr/bin/env python3\n"
                "import json, pathlib, sys\n"
                f"pathlib.Path({json.dumps(str(captured_prompt))}).write_text(sys.stdin.read(), encoding='utf-8')\n"
                "print(json.dumps({'type':'result','num_turns':1,'total_cost_usd':0.01,'result':json.dumps({'verdict':'FOLLOWED','quote':'ok','reason':'ok'})}))\n",
                encoding="utf-8",
            )
            mock_grade.chmod(0o755)
            repo_gym._grade_probe_adherence(
                repo=repo, probe=valid_p[0], diff_text="+ def list, do: []\n",
                files_edited=["lib/users.ex"], claude_cmd=str(mock_grade),
                model=None, empty_mcp_path=empty_mcp, timeout=30,
            )
            self.assertIn("REALISM:", captured_prompt.read_text(encoding="utf-8"))

            # Bonus #15: prune reads probes/latest.json
            (state_dir / "probes").mkdir(parents=True, exist_ok=True)
            (state_dir / "probes" / "latest.json").write_text(json.dumps({
                "rules": [{"rule_file": ".claude/rules/u.md", "outcome": "PRUNE_REDUNDANT"}]
            }), encoding="utf-8")
            pr = repo_gym.run_prune(repo, state_dir, apply_changes=False)
            self.assertEqual(len(pr["rule_candidates"]), 1)
            self.assertTrue(pr["rule_candidates"][0]["removable"])

    def test_fairness_reasons_do_not_leak_in_logs_or_redacted_report(self) -> None:
        """Bug #14: sealed SQL/test details in fairness reasons stay in fairness_private.json only."""
        with tempfile.TemporaryDirectory() as tmp:
            repo = pathlib.Path(tmp) / "repo"
            state_dir = pathlib.Path(tmp) / "state"
            (repo / "src").mkdir(parents=True)
            (repo / "tests").mkdir(parents=True)
            (repo / "src" / "app.py").write_text("def val():\n    return 1\n", encoding="utf-8")
            (repo / "tests" / "test_app.py").write_text(
                "import unittest\nfrom src.app import val\n"
                "class T(unittest.TestCase):\n    def test_v(self):\n        self.assertEqual(val(), 1)\n",
                encoding="utf-8",
            )
            _git(repo, "init")
            _commit(repo, "base", "2026-01-01T10:00:00Z")
            (repo / "src" / "app.py").write_text("def val():\n    return 7\n", encoding="utf-8")
            (repo / "tests" / "test_app.py").write_text(
                "import unittest\nfrom src.app import val\n"
                "class T(unittest.TestCase):\n    def test_v(self):\n        self.assertEqual(val(), 7)\n",
                encoding="utf-8",
            )
            _commit(repo, "fix val to 7", "2026-01-05T10:00:00Z")
            repo_gym.main(["snapshot", "--repo", str(repo), "--state-dir", str(state_dir)])
            repo_gym.main(["mine", "--repo", str(repo), "--state-dir", str(state_dir), "--source", "git", "--holdout-count", "1"])

            secret_sql = "SELECT secret_col FROM private_tbl WHERE flag = 1"
            mock_fair = pathlib.Path(tmp) / "mock_fair.py"
            mock_fair.write_text(
                "#!/usr/bin/env python3\n"
                "import json, sys\n"
                "sys.stdin.read()\n"
                f"res = {{'verdict': 'UNDERSPECIFIED', 'reason': 'Test checks {secret_sql}'}}\n"
                "print(json.dumps({'type':'result','num_turns':1,'total_cost_usd':0.01,'result':json.dumps(res)}))\n",
                encoding="utf-8",
            )
            mock_fair.chmod(0o755)

            import io
            from contextlib import redirect_stderr, redirect_stdout
            err_buf = io.StringIO()
            out_buf = io.StringIO()
            with redirect_stderr(err_buf), redirect_stdout(out_buf):
                repo_gym.main([
                    "eval", "--repo", str(repo), "--state-dir", str(state_dir),
                    "--test-cmd", f"{sys.executable} -m unittest {{test_files}}",
                    "--claude-cmd", str(mock_fair),
                    "--fairness-check", "--limit", "1", "--trials", "1", "--json",
                ])
            self.assertNotIn(secret_sql, err_buf.getvalue())
            self.assertNotIn(secret_sql, out_buf.getvalue())
            rep_red = json.loads((state_dir / "runs" / "latest.json").read_text(encoding="utf-8"))
            self.assertNotIn(secret_sql, json.dumps(rep_red))
            priv_files = list((state_dir / "runs").glob("*/fairness_private.json"))
            self.assertTrue(priv_files)
            self.assertIn(secret_sql, priv_files[0].read_text(encoding="utf-8"))


class TestV082FeedbackFixes(unittest.TestCase):
    def test_compile_rules_reports_cli_error_and_unreadable_instead_of_dropped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = pathlib.Path(tmp) / "repo"
            state_dir = pathlib.Path(tmp) / "state"
            (repo / "lib").mkdir(parents=True)
            (repo / "lib" / "app.ex").write_text("defmodule App do\nend\n", encoding="utf-8")
            _git(repo, "init")
            _commit(repo, "init", "2026-01-01T10:00:00Z")
            (state_dir / "synthesis").mkdir(parents=True, exist_ok=True)
            (state_dir / "synthesis" / "report.json").write_text(json.dumps({
                "clusters": [{
                    "id": "R01",
                    "title": "No IO.inspect",
                    "rule": "Do not call IO.inspect.",
                    "paths": ["lib/"],
                    "symbols": [],
                    "recommendation": "CORE_ADD",
                }]
            }), encoding="utf-8")

            # 1. CLI error -> COMPILE_ERROR, exit code 1
            cli_err = pathlib.Path(tmp) / "cli_err.py"
            cli_err.write_text("#!/usr/bin/env python3\nimport sys\nsys.stderr.write('auth error')\nsys.exit(1)\n", encoding="utf-8")
            cli_err.chmod(0o755)
            rc_err = repo_gym.main([
                "compile-rules", "--repo", str(repo), "--state-dir", str(state_dir),
                "--claude-cmd", str(cli_err), "--no-verigate-apply", "--json",
            ])
            self.assertEqual(rc_err, 1)
            rep_err = json.loads((state_dir / "compile_rules_report.json").read_text(encoding="utf-8"))
            self.assertEqual(rep_err["entries"][0]["status"], "COMPILE_ERROR")
            self.assertNotIn("Dropped as generic", rep_err["entries"][0]["detail"])
            self.assertIn("auth error", rep_err["entries"][0]["detail"])

            # 2. Unreadable non-JSON -> UNREADABLE_RESPONSE, exit code 1
            cli_bad = pathlib.Path(tmp) / "cli_bad.py"
            cli_bad.write_text(
                "#!/usr/bin/env python3\nimport json, sys\nsys.stdin.read()\n"
                "print(json.dumps({'type':'result','num_turns':1,'result':'Sorry I cannot help with that.'}))\n",
                encoding="utf-8",
            )
            cli_bad.chmod(0o755)
            rc_bad = repo_gym.main([
                "compile-rules", "--repo", str(repo), "--state-dir", str(state_dir),
                "--claude-cmd", str(cli_bad), "--no-verigate-apply", "--json",
            ])
            self.assertEqual(rc_bad, 1)
            rep_bad = json.loads((state_dir / "compile_rules_report.json").read_text(encoding="utf-8"))
            self.assertEqual(rep_bad["entries"][0]["status"], "UNREADABLE_RESPONSE")
            self.assertIn("Errors/Unreadable:", repo_gym.repo_gym_compiler.render_compile_rules_markdown(rep_bad))

            # 3. Explicit kind=drop -> DROPPED, exit code 0
            cli_drop = pathlib.Path(tmp) / "cli_drop.py"
            cli_drop.write_text(
                "#!/usr/bin/env python3\nimport json, sys\nsys.stdin.read()\n"
                "print(json.dumps({'type':'result','num_turns':1,'result':json.dumps({'kind':'drop','title':'t','reason':'generic style'})}))\n",
                encoding="utf-8",
            )
            cli_drop.chmod(0o755)
            rc_drop = repo_gym.main([
                "compile-rules", "--repo", str(repo), "--state-dir", str(state_dir),
                "--claude-cmd", str(cli_drop), "--no-verigate-apply", "--json",
            ])
            self.assertEqual(rc_drop, 0)
            rep_drop = json.loads((state_dir / "compile_rules_report.json").read_text(encoding="utf-8"))
            self.assertEqual(rep_drop["entries"][0]["status"], "DROPPED")
            self.assertEqual(rep_drop["entries"][0]["detail"], "generic style")

    def test_extract_installed_deps_elixir_and_ts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = pathlib.Path(tmp) / "repo"
            repo.mkdir(parents=True)
            (repo / "mix.lock").write_text(
                '%{\n'
                '  "oban": {:hex, :oban, "2.19.2", "abc", [:mix], [], "hexpm", "def"},\n'
                '  "phoenix_live_view": {:hex, :phoenix_live_view, "1.0.5", "abc", [:mix], [], "hexpm", "def"},\n'
                '}\n',
                encoding="utf-8",
            )
            (repo / "mix.exs").write_text('elixir: "~> 1.18",\n{:oban, "~> 2.15"}\n', encoding="utf-8")
            (repo / "package.json").write_text(json.dumps({"dependencies": {"next": "^14.0.0", "zod": "^3.22.0"}}), encoding="utf-8")
            (repo / "package-lock.json").write_text(json.dumps({
                "packages": {
                    "node_modules/next": {"version": "15.2.1"},
                    "node_modules/zod": {"version": "3.24.2"},
                }
            }), encoding="utf-8")
            (repo / ".tool-versions").write_text("elixir 1.18.3-otp-27\nnodejs 22.14.0\n", encoding="utf-8")

            deps = repo_gym.extract_installed_deps(repo)
            self.assertEqual(deps["packages"]["oban"], "2.19.2")
            self.assertEqual(deps["packages"]["phoenix_live_view"], "1.0.5")
            # Lockfile overrides package.json range
            self.assertEqual(deps["packages"]["next"], "15.2.1")
            self.assertEqual(deps["runtimes"]["elixir"], "1.18.3-otp-27")

            matched = repo_gym.match_rule_installed_deps(
                "Phoenix.LiveView and Oban workarounds when using Next.js server actions",
                deps,
            )
            self.assertEqual(matched["oban"], "2.19.2")
            self.assertEqual(matched["phoenix_live_view"], "1.0.5")
            self.assertEqual(matched["next"], "15.2.1")

    def test_synthesize_drops_outdated_library_claim_even_with_full_agreement(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = pathlib.Path(tmp) / "repo"
            state_dir = pathlib.Path(tmp) / "state"
            (repo / "lib").mkdir(parents=True)
            (repo / "lib" / "worker.ex").write_text("defmodule App.Worker do\n  def run, do: :ok\nend\n", encoding="utf-8")
            (repo / "mix.lock").write_text(
                '%{"oban": {:hex, :oban, "2.19.2", "abc", [:mix], [], "hexpm", "def"}}\n',
                encoding="utf-8",
            )
            _git(repo, "init")
            _commit(repo, "init", "2026-01-01T10:00:00Z")
            state_dir.mkdir(parents=True, exist_ok=True)
            (state_dir / "train_digest.md").write_text("# Digest\nOld note about Oban.\n", encoding="utf-8")

            mock_cli = pathlib.Path(tmp) / "mock_claim.py"
            mock_cli.write_text(
                "#!/usr/bin/env python3\n"
                "import json, sys\n"
                "prompt = sys.stdin.read()\n"
                "if 'fact-checking repository coding rules' in prompt:\n"
                "    out = [{'id':'R01','verdict':'outdated_claim','reason':'Oban 2.19.2 supports unique states natively.'}]\n"
                "    print(json.dumps({'type':'result','num_turns':1,'total_cost_usd':0.01,'result':json.dumps(out)}))\n"
                "else:\n"
                "    out = [{'title':'Oban unique states','rule':'Oban does not support unique states in workers.','paths':['lib/'],'symbols':[],'severity':'critical','evidence':'old PR'}]\n"
                "    print(json.dumps({'type':'result','num_turns':1,'total_cost_usd':0.01,'result':json.dumps(out)}))\n",
                encoding="utf-8",
            )
            mock_cli.chmod(0o755)

            repo_gym.main([
                "synthesize", "--repo", str(repo), "--state-dir", str(state_dir),
                "--trees", "2", "--workers", "1", "--mode", "from-scratch",
                "--no-check-rare", "--claude-cmd", str(mock_cli), "--json",
            ])
            srep = json.loads((state_dir / "synthesis" / "report.json").read_text(encoding="utf-8"))
            self.assertEqual(len(srep["clusters"]), 1)
            cl = srep["clusters"][0]
            self.assertEqual(cl["dep_versions_matched"], {"oban": "2.19.2"})
            self.assertEqual(cl["claim_verdict"], "outdated_claim")
            self.assertEqual(cl["recommendation"], "DROP_OUTDATED_CLAIM")
            self.assertIn("claim: outdated_claim", (state_dir / "synthesis" / "shortlist.md").read_text(encoding="utf-8"))

            # compile-rules must skip DROP_OUTDATED_CLAIM clusters
            repo_gym.main([
                "compile-rules", "--repo", str(repo), "--state-dir", str(state_dir),
                "--no-llm", "--no-verigate-apply", "--json",
            ])
            crep = json.loads((state_dir / "compile_rules_report.json").read_text(encoding="utf-8"))
            self.assertEqual(crep["compiled_rules"], [])
            self.assertEqual(crep["entries"], [])


if __name__ == "__main__":
    unittest.main()
