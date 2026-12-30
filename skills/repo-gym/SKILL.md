---
name: repo-gym
description: >-
  Mine a repository's PR history, review comments, bug-fix hotspots, and test
  suite into a concise, layered Claude Code harness (CLAUDE.md, path-scoped
  .claude/rules/, and optional .claude/skills/), then benchmark baseline vs.
  treated performance on held-out historical PRs using isolated git worktrees.
disable-model-invocation: true
---

# Repo Gym (`/repo-gym`)

Teach Claude Code how to work in this repository—and **prove with an A/B PR-replay benchmark** whether the generated harness actually improves pass rate, turns, or file recall without bloating context or overfitting.

**Running the CLI:** Use `repo-gym` if on `PATH`, otherwise `scripts/repo-gym` inside this skill's directory (or `<plugin-root>/bin/repo-gym`).

> **Holdout Firewall (Mandatory):** Never read, grep, or inspect `<state_dir>/holdout/`, `<state_dir>/holdout.json`, or any holdout PR diff/commit during harness authoring. Only read `<state_dir>/train_digest.md`, `<state_dir>/filtered_learnings_index.md` (if generated), and the live repository. When `--learnings-dir` is used, NEVER read raw files directly from `--learnings-dir` or its unfiltered `INDEX.md`—only read specific files listed in `filtered_learnings_index.md`.

---

## Zero-Prompt Autonomous Workflow

The user only needs to type `/repo-gym` (or `/repo-gym /path/to/learnings`) — **do not ask them for test commands, flags, worker counts, or timeouts**. Drive all phases automatically:

1. Run `doctor` + `snapshot`, discover and verify the fastest single-file test command (plus `--setup-cmd` / `--teardown-cmd` if deps or test DBs need setup/cleanup).
2. Auto-size `mine`: use `--days 180 --limit 1500 --holdout-count 20` on large active repos (GraphQL pagination avoids Search's 1,000-PR cap), or `--limit 80 --holdout-count 10` on smaller repos; pass `--learnings-dir` if the user supplied a folder path.
3. Run `repo-gym synthesize --repo . --trees 6 --workers 3 --markdown` (dual `from-scratch` vs `review` forest over `train_digest.md` with Agreement × Severity ranking, nudge-bloat drop, and live `HEAD` verification of rare+critical traps), author concise `CLAUDE.md` / `.claude/rules/*.md` from the shortlist, and pass `audit-harness --strict --strict-symbols`. Then run `repo-gym probe --repo . --markdown` to measure each new rule directly (`KEEP` vs `PRUNE_REDUNDANT` vs `REWRITE_INEFFECTIVE`) and prune redundant rules before spending money on PR replay.
4. Run a lean non-regression `eval` with `--no-harm --prompt-style ticket --fairness-check --prefer-rule-covered --calibrate-baseline 2 --workers 2` (keeps both `K/K` and `0/K` baseline tasks to catch regressions and new wins; records actual loaded rules and agent-reported rule conflicts; pass `--max-cost <usd>` to cap spend; saves transcripts and diffs for every run; resumes with `--resume latest`). Run `repo-gym review --votes 3` for isolated position-swapped blind A/B judging (`--tools ""`, empty temp cwd, task context included, `UNREADABLE` reported separately).
5. Act on the verdict automatically (keep `IMPROVED`, report `NO_DETECTABLE_DIFFERENCE` honestly, at most 1 pruning retry on `REGRESSED`/`NO_DETECTABLE_DIFFERENCE`, auto-rollback if still `REGRESSED`) and present the concise scorecard + rule coverage report.

---

## Phase 0: Doctor, Snapshot & Verified Test Command

1. Run `repo-gym doctor --repo . --json` to inspect `source_mode` (`github` vs `git`), `claude` CLI availability, existing harness files, and language/test hints.
2. Run `repo-gym snapshot --repo .` to save an exact backup of any existing `CLAUDE.md`, `.claude/rules/`, and `.claude/skills/` under `/tmp/repo-gym/<slug>/backup/`.
3. Discover and **actually run** the repo's fastest deterministic single-test command (e.g., `pytest {test_files}`, `python3 -m unittest {test_files}`, `npx vitest run {test_files}`, `mix test {test_files}`, `go test ./...`). Only record commands you personally verified exit `0` when passing. If the environment needs a setup step in fresh worktrees (like symlinking `node_modules` or activating a virtualenv), record `--setup-cmd`.

---

## Phase 1: Mine PR History & Chronological Holdout Split

Run:

```bash
repo-gym mine --repo . --source auto --limit 80 --holdout-count 5 [--learnings-dir /path/to/learnings] [--learnings-repo <name>] --markdown
```

This pulls merged GitHub PRs (including inline review comments via `gh`) with graceful fallback to `git log --first-parent`, selects the **newest 5 eligible PRs** (touching ≥ 1 prod file and ≥ 1 test file) as a sealed holdout set, and writes `<state_dir>/train_digest.md` from **strictly older** items only.

If you have an external code-review bot learnings directory, pass `--learnings-dir <path>`: `repo-gym mine` filters it to the target repo, strips reviewer-meta entries (`false-positive`, `meta-review`, `bot-verdicts`, etc.), enforces the chronological holdout cutoff (`created:` strictly older than cutoff date and excludes holdout `source_pr` numbers), clusters recurring bug themes, adds Section 5 to `train_digest.md`, and writes `<state_dir>/filtered_learnings_index.md`.

Read `<state_dir>/train_digest.md` (and inspect referenced files in the live repo as needed to verify facts are still current). **Do NOT open `holdout.json`, `holdout/*.test.patch`, or the raw `--learnings-dir` / its `INDEX.md`.**

---

## Phase 2: Author the 3-Layer Harness & Audit

Follow [harness-guidelines.md](references/harness-guidelines.md) strictly—bloat *hurts* coding agents:

1. **`CLAUDE.md` / `AGENTS.md`** (always loaded — target ≤ 120 lines, hard cap 150):
   - Verified build, test (single-file & full), lint, and typecheck commands.
   - Brief architecture map (key directories & data flow — **no** giant directory trees).
   - Repo-wide invariants & recurring non-obvious traps from PR reviews/reverts.
2. **`.claude/rules/*.md`** (loaded only on matching paths via `paths:` frontmatter):
   - Subsystem-specific gotchas, review feedback, and cross-file co-change invariants.
   - When `--learnings-dir` was provided, compress recurring bug clusters and `[cross-repo]` contracts from Section 5 of `train_digest.md` into crisp, actionable rules scoped using their extracted `paths:` hints.
   - Every glob in `paths:` must match ≥ 1 tracked file in the repo.
3. **`.claude/skills/<workflow>/SKILL.md`** (optional — only when a repeatable multi-step workflow appears ≥ 2 times in training history, e.g., migrations or codegen).

Run the static, symbol-freshness, & leakage auditor:

```bash
repo-gym audit-harness --repo . --strict --markdown
# Optional: fail on stale backticked paths/symbols against HEAD
repo-gym audit-harness --repo . --strict --strict-symbols --markdown
```

Fix every `ERROR` (`CLAUDE_MD_BLOAT`, `RULE_FRONTMATTER`, `SKILL_FRONTMATTER`, `HOLDOUT_LEAKAGE`, and stale refs under `--strict-symbols`) before running the benchmark.

---

## Phase 3: Automated A/B PR-Replay Benchmark

Run the isolated evaluation comparing Arm A (`baseline` from snapshot) vs. Arm B (`treated` from live repo) on the sealed holdout set. See [replay-design.md](references/replay-design.md) for isolation guarantees.

```bash
repo-gym eval --repo . --test-cmd "<verified-cmd>" [--setup-cmd "<cmd>"] [--teardown-cmd "<cmd>"] \
  --limit 5 --trials 2 --workers 2 --prompt-style ticket --skip-underspecified \
  --calibrate-baseline 2 --max-turns 40 --markdown
# Optional multi-vote position-swapped blind A/B diff review of saved patches:
repo-gym review --repo . --votes 3 --markdown
# Resume an interrupted run cleanly from partial.jsonl:
repo-gym eval --repo . --test-cmd "<verified-cmd>" --resume latest --workers 2 --markdown
```

- Pre-flight validates every holdout task is genuinely **Fail-to-Pass (F2P)** at `base_commit` and passing at `head_commit` before spending Claude turns.
- `--prefer-rule-covered` (default on) selects tasks touching changed `.claude/rules/*.md` files first and reports per-rule coverage.
- `--calibrate-baseline K` drops saturated `0/K` and `K/K` tasks and then runs **fresh** paired trials (zero regression-to-the-mean bias).
- Every run saves its full diff under `runs/<run_id>/diffs/` automatically (even without `--keep-worktrees`).
- Defaults to `--isolation archive` (single-commit snapshot with **zero future git history** — note: archive sandboxes are standalone `/tmp` repos, so key per-sandbox DBs off `REPO_GYM_SANDBOX_DIR` or `REPO_GYM_WORKER_ID`/`MIX_TEST_PARTITION`), `--setting-sources project,local`, `--strict-mcp-config`, `stdin` prompt delivery (hidden from `ps`), auto-derived `--allowedTools` for your test command, and `stream-json --verbose` turn/tool counting.
- Pass `--teardown-cmd "<cmd>"` to clean up ephemeral databases/containers created inside each sandbox (`REPO_GYM_SANDBOX_DIR`).
- Prints live progress to `stderr`, appends every completed trial to `partial.jsonl`, redacts PR titles/IDs in default reports (`report.json`; full copy saved to `report_unredacted.json`).
- Grading restores all test files and applies the sealed `.test.patch` after the agent finishes (preventing test tampering).

---

## Phase 4: Decide, Diagnose (Max 1 Retry), or Rollback

Present the exact `repo-gym eval` scorecard to the user:

- **`IMPROVED` or `IMPROVED_EFFICIENCY`:** Keep the harness and summarize the files added/changed for human review before committing.
- **`TENTATIVE_IMPROVEMENT`:** Treated beat baseline, but statistical confidence is low (`p > 0.10` or mixed regressions). Re-run with `--trials 3` or more tasks before treating it as a confirmed win.
- **`REGRESSED` or `NO_DETECTABLE_DIFFERENCE`:**
  1. Run `repo-gym diagnose --repo . --markdown` to see which tasks regressed/failed and which `.claude/rules/*.md` globs were active.
  2. Perform **at most 1 pruning/tightening pass** using *general* repository principles only (cut noisy or conflicting rules, sharpen vague commands — never add hints for specific holdout tasks).
  3. Re-run `repo-gym audit-harness --repo . --strict` and `repo-gym eval ... --markdown`.
  4. If the verdict is **still `REGRESSED`**, run `repo-gym rollback --repo .` to restore the exact pre-run state and report honestly that the harness did not beat baseline.
- **`INCONCLUSIVE`:** Report clearly why (e.g., 0 validated F2P tasks or 0/N on both arms) and suggest checking `--test-cmd`, `--setup-cmd`, or raising `--max-turns`. Do not claim improvement.

---

## Bonus: Spatio-Temporal Task Navigation (`guide`)

Use `repo-gym guide` at the start of any feature or bugfix to locate likely entrypoints, historical co-change neighbors, bugfix hotspots, active `.claude/rules/*.md`, and matching pre-cutoff review lessons:

```bash
repo-gym guide --repo . --task "<short task description>" --markdown
```
