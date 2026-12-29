# Repo Gym

[![CI](https://github.com/nimeetshah0/repo-gym/actions/workflows/ci.yml/badge.svg)](https://github.com/nimeetshah0/repo-gym/actions/workflows/ci.yml)

**Mine your repo's PR history, review comments, and test suite into a verified Claude Code harness—then prove with an isolated A/B PR-replay benchmark whether it actually helps.**

You can't fine-tune Claude's weights on a subscription, so **Repo Gym** applies the same training-and-eval loop to your repo's *harness* (`CLAUDE.md`, path-scoped `.claude/rules/`, and optional `.claude/skills/`). It keeps the training digest strictly separated from held-out recent PRs, audits for bloat and leakage, runs baseline vs. treated Claude Code in isolated `/tmp` git worktrees, and rolls back automatically if the harness regresses.

## How It Works

```mermaid
flowchart TD
    A["/repo-gym"] --> B["doctor + snapshot<br/>(backup existing harness)"]
    B --> C["mine PRs / git history<br/>(chronological holdout split)"]
    C --> D["train_digest.md<br/>(older PRs, reviews, co-changes)"]
    C --> E["holdout.json + .test.patch<br/>(newest F2P PRs, SHA-256 sealed)"]
    D --> F["Author 3-layer harness<br/>(CLAUDE.md + .claude/rules/ + skills)"]
    F --> G["audit-harness --strict<br/>(bloat, globs, leakage check)"]
    G --> H["eval A/B PR replay<br/>(isolated /tmp worktrees)"]
    E --> H
    H --> I{"Verdict"}
    I -- "IMPROVED / EFFICIENCY" --> J["Keep harness & summarize"]
    I -- "REGRESSED / NEUTRAL" --> K["diagnose + 1 pruning pass<br/>(rollback if still REGRESSED)"]
```

## What Repo Gym Checks & Produces

1. **Snapshot & Safe Rollback (`snapshot` / `rollback`):** Backs up any pre-existing `CLAUDE.md`, `.claude/rules/`, and `.claude/skills/` under `/tmp/repo-gym/<slug>/backup/` so you can always revert cleanly.
2. **PR & Review Mining with Chronological Firewall (`mine`):** Pulls merged GitHub PRs + inline review comments via `gh` (with `git log --first-parent` fallback), holds out the newest eligible bug-fix/feature PRs with SHA-256 sealed `.test.patch` files, and excludes everything at or newer than the cutoff from `train_digest.md`. Optionally pass `--learnings-dir <path>` to ingest an external review-bot learnings corpus—automatically scoped to the target repo, stripped of reviewer-meta tags, chronologically firewalled against holdout leakage, and clustered by recurring bug theme into `train_digest.md` + `filtered_learnings_index.md`.
3. **Anti-Bloat & Leakage Audit (`audit-harness`):** Enforces concise `CLAUDE.md` limits (warns > 120 lines, fails > 150 lines or large ASCII directory trees), validates `.claude/rules/*.md` `paths:` globs match real tracked files, checks `SKILL.md` frontmatter, and catches holdout PR number, commit SHA, or 5-gram diff leakage.
4. **Isolated A/B PR-Replay Eval (`eval`):** Validates each holdout task is genuinely **Fail-to-Pass (F2P)** before spending agent turns, runs baseline vs. treated in fresh detached `git worktree`s under `/tmp/repo-gym/` with `CLAUDECODE` unset and `CLAUDE_CODE_DISABLE_AUTO_MEMORY=1`, restores test files before applying the sealed `.test.patch` (anti-cheat), and outputs an honest verdict (`IMPROVED`, `IMPROVED_EFFICIENCY`, `REGRESSED`, `NEUTRAL`, or `INCONCLUSIVE`).
5. **Failure Diagnosis (`diagnose`):** Maps failing/regressed tasks to the exact active `.claude/rules/*.md` globs injected during the run for targeted pruning without leaking holdout fixes.

## Requirements

- **Python ≥ 3.9** (zero third-party dependencies — stdlib only)
- **git**
- **Optional (recommended for PR review mining):** [`gh`](https://cli.github.com/) authenticated with GitHub (`gh auth status`)
- **For Step 4 A/B eval:** `claude` CLI (Claude Code)

## Install

### Claude Code
```bash
claude plugin marketplace add nimeetshah0/repo-gym
claude plugin install repo-gym@repo-gym
```
Then inside any repository:
```text
/repo-gym
```

### Any Agent (`npx skills` — Cursor, Windsurf, Gemini CLI, Claude Code, Codex)
```bash
npx skills add nimeetshah0/repo-gym
```

### Antigravity
Install into `~/.gemini/config/plugins/repo-gym/` (or run `agy plugin install https://github.com/nimeetshah0/repo-gym`).

## CLI Quickstart

```bash
repo-gym doctor --repo .
repo-gym snapshot --repo .
repo-gym mine --repo . --source auto --limit 80 --holdout-count 5 --markdown
# Optional: include filtered, pre-cutoff review-bot learnings
repo-gym mine --repo . --learnings-dir /path/to/learnings --markdown
repo-gym audit-harness --repo . --strict --markdown
repo-gym eval --repo . --test-cmd "pytest {test_files}" --limit 5 --max-turns 25 --markdown
repo-gym diagnose --repo . --markdown
repo-gym rollback --repo .
```

All ephemeral state, backups, digests, holdouts, worktrees, and eval reports live under `/tmp/repo-gym/<repo-slug>/`—zero temp files are ever written into your repository.

## License

MIT © [Nimeet Shah](https://github.com/nimeetshah0)
