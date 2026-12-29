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

## 3. Sandbox & Environment Isolation

Each `(task, arm, trial)` runs in its own isolated sandbox under `/tmp/repo-gym/<repo-slug>/worktrees/<run_id>/`:
- **Default `--isolation archive`:** Extracts `git archive <base_commit>` into a fresh directory and initializes a single-commit git repo (`git init -b base`). **Future commits and fixes do not exist in `.git`.** (Pass `--isolation worktree` only if a tool requires a linked worktree.)
- Clears any tracked `CLAUDE.md`, `AGENTS.md`, `.claude/rules/`, `.claude/skills/` and overlays **only** that arm's harness files.
- Never applies the holdout `.test.patch` before the agent runs.
- Delivers the task prompt via **`stdin`** (never CLI `argv`) so it never leaks into `ps` process listings.
- Passes `--setting-sources project,local --strict-mcp-config --mcp-config <empty_mcp.json>` to exclude the user's global `~/.claude/CLAUDE.md`, user settings, and MCP servers.
- Unsets `CLAUDECODE` and sets `CLAUDE_CODE_DISABLE_AUTO_MEMORY=1`.
- Streams `--output-format stream-json --verbose --no-session-persistence --max-turns <N>` and counts actual `assistant` messages and `tool_use` blocks (taking `max(reported_num_turns, assistant_turns)`).
- Runs optional `--teardown-cmd` inside `finally:` before deleting each sandbox (sets `REPO_GYM_SANDBOX_DIR`).
- Appends every completed trial immediately to `partial.jsonl` and logs live progress to `stderr`.
- Redacts PR IDs/titles and ground-truth `prod_files` from stdout, `report.json`, and `diagnose` by default (`--show-titles` for human post-mortem; unredacted copy saved to `report_unredacted.json`).

## 4. Anti-Cheat Grading

After the agent finishes, `repo-gym eval`:
1. Re-verifies the SHA-256 of every sealed `.test.patch` before the run (`HOLDOUT_TAMPERED` on mismatch).
2. Restores all holdout `test_files` back to `HEAD` (the base snapshot) or deletes newly created test files so an agent cannot pass by modifying or deleting tests.
3. Applies the sealed `.test.patch` and runs `--test-cmd`.

## 5. Statistical Uncertainty & Honest Verdicts

`repo-gym eval` supports `--trials K` independent trials per `(task, arm)` and reports the **exact two-sided McNemar sign-test `p`-value** over discordant paired trials plus **95% Wilson score confidence intervals**.

| Verdict | Condition |
| :--- | :--- |
| `IMPROVED` | `treated > baseline`, `0` regressed trials, and exact McNemar `p <= 0.10` |
| `TENTATIVE_IMPROVEMENT` | `treated > baseline`, but `p > 0.10` or `>= 1` regressed trial (re-run with `--trials 3` or more tasks) |
| `IMPROVED_EFFICIENCY` | Equal pass rate (`> 0`), `0` regressions, duration did not regress `> 5%`, and turns/tool calls reduced `>= 15%` (or duration `>= 20%`) |
| `REGRESSED` | `treated < baseline`, or `>= 1` regressed trial with equal/lower pass rate |
| `NEUTRAL` | Equal pass rate without meaningful efficiency gain |
| `INCONCLUSIVE` | 0 paired trials, or both arms passed 0 trials |
