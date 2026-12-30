# Repo Gym

[![CI](https://github.com/nimeetshah0/repo-gym/actions/workflows/ci.yml/badge.svg)](https://github.com/nimeetshah0/repo-gym/actions/workflows/ci.yml)

**Mine your repo's PR history, review comments, and test suite into fast `<2s` automatic Claude Code hooks, compiled checks, and LSP setup—then prove with an isolated A/B PR-replay benchmark whether they actually help.**

You can't fine-tune Claude's weights on a subscription, so **Repo Gym** turns mined PR history into deterministic guardrails (`.claude/checks/`, `.claude/hooks/`, `.claude/settings.json`), routes non-lintable traps to `verigate trap`, trims bloated `CLAUDE.md` prose, and A/B benchmarks baseline vs. treated in isolated `/tmp` sandboxes—with byte-exact rollback if anything regresses.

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

1. **Snapshot & Safe Rollback (`snapshot` / `rollback`):** Backs up any pre-existing `CLAUDE.md`, `AGENTS.md`, `.claude/rules/`, and `.claude/skills/` under `/tmp/repo-gym/<slug>/backup/` so you can always revert cleanly.
2. **PR & Review Mining with Chronological Firewall (`mine`):** Pulls merged GitHub PRs + inline review comments via `gh` (with `--since`/`--days` and `git log --first-parent` fallback), stratifies review comments across time while boosting resolved/recurring findings, writes all pre-cutoff comments to `train_review_comments.jsonl`, and seals the newest eligible PRs with SHA-256 `.test.patch` files. Optionally pass `--learnings-dir <path>` to ingest an external review-bot learnings corpus.
3. **Snapshot-Aware Anti-Bloat, Freshness & Leakage Audit (`audit-harness`):** Skips unchanged pre-existing files (and checks only added diff lines on modified files) to prevent false-positive leakage errors, checks `CLAUDE.md`/`AGENTS.md` bloat, validates `.claude/rules/*.md` `paths:` globs, checks `SKILL.md` frontmatter, warns if harness paths match `.gitignore` (`HARNESS_GITIGNORED`), checks backticked paths & symbols against live `HEAD` (`STALE_PATH_REF` / `STALE_SYMBOL_REF` with rename suggestions; `--strict-symbols` upgrades to `ERROR`), and catches holdout PR/SHA/5-gram leakage.
4. **Parallel, Resumable & Cluster-Aware A/B PR-Replay Eval (`eval` + `review`):** Validates each holdout task is genuinely **Fail-to-Pass (F2P)** before spending agent turns, prefers tasks covering changed `.claude/rules/*.md` files with per-rule coverage reporting, supports `--prompt-style ticket`, `--skip-underspecified`, and `--calibrate-baseline K` (using fresh paired trials after screening), saves every run's patch under `runs/<run_id>/diffs/` by default, warns about shared test DBs under `--isolation archive`, runs across `--workers N` parallel sandboxes with `--resume`, reports **task-level cluster permutation `p`-values** (`IMPROVED`, `TENTATIVE_IMPROVEMENT`, `IMPROVED_EFFICIENCY`, `REGRESSED`, `NO_DETECTABLE_DIFFERENCE`, or `INCONCLUSIVE`), and includes optional blind A/B diff review (`repo-gym review`).
5. **Failure Diagnosis (`diagnose`):** Maps failing/regressed tasks to the exact active `.claude/rules/*.md` globs injected during the run for targeted pruning without leaking holdout fixes.
6. **Spatio-Temporal Task Navigation (`guide`):** Uses the holdout-safe `train_graph.json` built by `mine` to surface likely entrypoint files, historical co-change neighbors, bugfix/revert hotspots, active `.claude/rules/*.md`, and relevant past review lessons for any task (`repo-gym guide --task "..."`).

Part of the 3-skill engineering stack: **`repo-gym`** (onboarding & harness eval) + **`verigate`** (pre-PR correctness gate) + [**`perf-gym`**](https://github.com/nimeetshah0/perf-gym) (profiler-guided performance optimization).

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
repo-gym synthesize --repo . --trees 6 --workers 3 --markdown
repo-gym compile-rules --repo . --markdown
repo-gym init-hooks --repo . --markdown
repo-gym prune --repo . --markdown
repo-gym audit-harness --repo . --strict --markdown
repo-gym eval --repo . --test-cmd "pytest {test_files}" --limit 5 --trials 3 --max-turns 40 --markdown
repo-gym diagnose --repo . --markdown
repo-gym rollback --repo .
```

All ephemeral state, backups, digests, holdouts, worktrees, and eval reports live under `/tmp/repo-gym/<repo-slug>/`—zero temp files are ever written into your repository.

## License

MIT © [Nimeet Shah](https://github.com/nimeetshah0)
