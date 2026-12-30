# Harness Authoring Guidelines

A bloated or generic `CLAUDE.md` **reduces** coding agent accuracy by crowding out task context and distracting the model with facts it can read directly from the repo. Prefer **executable checks and hooks** (zero prompt token tax, fires only on violation) over Markdown prose.

## The Prose-to-Sensor Budget

| Layer | Loaded When | Target Budget | Put Here |
| :--- | :--- | :--- | :--- |
| `.claude/checks/` + `.claude/hooks/` | Only on edit/stop violation | `<2s` PostToolUse, `0` prompt tokens | Enforceable anti-patterns, PII/log guards, suppression blocks, fast `tsgo`/`mix compile` Stop checks. |
| `verigate trap` (`.verigate/traps.md`) | Only on matching triage/paths | 1–2 lines per trap | Non-lintable architectural traps, deploy order, cross-repo contracts. |
| `CLAUDE.md` | Every session | ≤ 100 lines (hard cap 150) | Verified test/build/lint commands and a 1-paragraph architecture map. |
| `.claude/rules/*.md` | Only when matching `paths:` | 15–30 lines per file | Fallback for non-lintable subsystem invariants when `verigate` is absent. |
| `.claude/skills/*/SKILL.md` | Only when triggered | 30–100 lines per skill | Repeatable multi-step workflows (migrations, codegen, adding a new endpoint/plugin). |

## What Earns a Line vs. What Gets Cut

**Include (high signal, non-obvious):**
- Exact verified command to run *one* test file quickly (plus required env flags or setup).
- Cross-file co-change invariants surfaced by PR history (e.g., *"Editing `src/schema/` requires regenerating `src/generated/types.ts` via `npm run codegen`."*).
- Recurring PR review corrections (e.g., *"Never store raw UTC strings in `billing/`; pass integer cents and `datetime` objects."*).
- Subtle bugs or reverts from training history that are still relevant in current code.

**Cut (low signal, bloat, or stale):**
- Giant ASCII directory trees (`├──` / `└──`).
- Standard language advice (*"write clean code"*, *"add error handling"*, *"use meaningful variable names"*).
- Restating obvious filenames or boilerplate README marketing copy.
- Rules copied from outdated PRs whose files no longer exist.
- Anything that references a holdout PR number, commit SHA, or specific test assertion.

## Example `.claude/rules/` File

```markdown
---
paths:
  - "src/billing/**"
  - "tests/billing/**"
---

# Billing Rules

- Represent all monetary amounts as integer minor units (cents), never floats.
- Any change to pricing tiers in `src/billing/plans.ts` must also update the webhook mapping in `src/billing/webhooks.ts`.
- Run `npx vitest run tests/billing/` after edits; the full suite is slow due to Docker fixtures.
```

## Distilling External Review-Bot Learnings (`--learnings-dir`)

When `repo-gym mine --learnings-dir <path>` is used, Section 5 of `train_digest.md` gives you pre-filtered, pre-cutoff learnings grouped by recurring topic cluster:
- **Compress clusters into invariants:** Turn 5 similar incidents into 1 short, durable rule—never copy entire incident post-mortems into `.claude/rules/`.
- **Preserve `[cross-repo]` contracts:** Single-repo git history cannot see upstream/downstream schema or nullability assumptions; these are often the highest-value rules.
- **Scope with real paths:** Use the extracted `paths:` hints to place each invariant under a matching `paths:` glob instead of `CLAUDE.md`.
- **Keep reviewer-meta out:** Do not add instructions about scoring reviews, false positives, or bot workflow mechanics.
