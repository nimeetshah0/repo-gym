# PR-Replay Eval Design & Guarantees

`repo-gym eval` treats your repo's git history as an **isolated, tamper-evident A/B benchmark** measuring whether a generated harness (`CLAUDE.md` + `.claude/rules/` + `.claude/skills/`) beats the pre-run baseline.

## 1. Chronological Holdout Firewall

Randomly splitting PRs leaks future fixes and refactors into training. Instead, `repo-gym mine`:
1. Sorts merged PRs / commits newest-first.
2. Selects the newest `holdout_count` eligible items (≥ 1 production file, ≥ 1 test file, bounded size, non-bot).
3. Sets `cutoff_ts` = oldest holdout item's timestamp.
4. Excludes **every** item with timestamp `>= cutoff_ts` from `train_digest.md`.

Additionally, `audit-harness` scans all harness files for holdout PR numbers, commit SHA prefixes (7+ chars), and 5-gram overlap with holdout diff additions.

## 2. Pre-Flight F2P Validation (Zero Wasted Tokens)

Before calling Claude on a holdout task, `repo-gym eval` checks:
- **At `base_commit` + sealed `.test.patch`:** `test_cmd` **must fail** (otherwise `SKIPPED_ALREADY_PASSES`).
- **At `head_commit` (when `--verify-gold` is enabled, default):** `test_cmd` **must pass** (otherwise `SKIPPED_ENV_BROKEN` with stderr tail so you can fix `--test-cmd` / `--setup-cmd`).
- Patch applies cleanly (otherwise `SKIPPED_PATCH_CONFLICT`).

## 3. Worktree & Environment Isolation

Each `(task, arm)` runs in its own detached `git worktree` under `/tmp/repo-gym/<repo-slug>/worktrees/<run_id>/`:
- Clears any tracked `CLAUDE.md`, `.claude/rules/`, `.claude/skills/` and overlays **only** that arm's harness files.
- Never applies the holdout `.test.patch` before the agent runs.
- Unsets `CLAUDECODE` (so nested headless runs work cleanly from inside a Claude Code session) and sets `CLAUDE_CODE_DISABLE_AUTO_MEMORY=1` (so prior session memory cannot contaminate the A/B test).
- Passes `--output-format json --no-session-persistence --max-turns <N>`.

## 4. Anti-Cheat Grading

After the agent finishes, `repo-gym eval`:
1. Re-verifies the SHA-256 of every sealed `.test.patch` before the run (`HOLDOUT_TAMPERED` on mismatch).
2. Restores all holdout `test_files` back to `base_commit` (or deletes newly created test files) so an agent cannot pass by modifying or deleting tests.
3. Applies the sealed `.test.patch` and runs `--test-cmd`.

## 5. Honest Verdicts

| Verdict | Condition |
| :--- | :--- |
| `IMPROVED` | `treated_passed > baseline_passed` |
| `IMPROVED_EFFICIENCY` | Equal pass rate (`> 0`), `0` regressions, and mean turns reduced ≥ 15% (or duration ≥ 20%) |
| `REGRESSED` | `treated_passed < baseline_passed`, or `regressed_by_harness > 0` with equal/lower pass rate |
| `NEUTRAL` | Equal pass rate without meaningful efficiency gain |
| `INCONCLUSIVE` | 0 validated F2P tasks, or both arms passed 0 tasks |
