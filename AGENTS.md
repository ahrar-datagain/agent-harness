# Agent Harness — Repository Map

Keep this file short (~100 lines). Put deep specs in `docs/` and enforce recurring
invariants mechanically in `sensors.py`, `verify-changed`, and `evals/`.

## Core Principles

- **Autonomy first, zero blocking `PreToolUse` guards.** Orient, warn, and provide fast
  mechanical backpressure; never lock out agents or force the owner to rescue a workflow.
- **One shared checkout, path-scoped work.** Commit and format by explicit path only
  (`git add -- <paths>`). Never `git add -A`, `git reset --hard`, or `git checkout -- .`.
- **Verify changed paths fast.** Run `harness verify-changed <paths>` during iteration
  and `harness land-check <paths>` before committing. Use clean `git archive` exports for
  release gates and `harness leak scan` before pushing.
- **No loops over rows.** Prove constant O(1) SQL / batched work at 1 vs. 1,000 items.

## Daily Core CLI

- `harness radar` — Live git-aware shared-checkout claims, collisions, and advisory hooks
- `harness brief` — Compact (<10-line) situational brief for session start / handoff
- `harness verify-changed [PATH ...]` — Fast path-scoped sensors + lint + typecheck + mapped tests
- `harness land-check [PATH ...] [--review-packet]` — Collisions, leak scan, AST sensors, safe `git add`, cold review packet
- `harness sensors [PATH ...]` — Architectural AST sensors with fix hints (`.harness-sensors.json`)
- `harness gc [--fix]` — Continuous hygiene audit (expired claims, dead git locks, `/dev/shm`, rule bloat)
- `harness t3-sync [--check | --apply]` — Self-healing T3 delivery bridge for the installed T3 version
- `harness doctor` — Read-only environment, skills, and T3 bridge health check (works from any cwd)

## Where Code Lives

- `packages/harness-core/src/harness_core/radar.py` — Shared-checkout Radar DB, brief, `land_check`, advisory hooks
- `packages/harness-core/src/harness_core/sensors.py` — Fast architectural AST/static sensors (`arch.*`)
- `packages/harness-core/src/harness_core/verify.py` — Changed-files-only verification loop
- `packages/harness-core/src/harness_core/gc.py` — Workspace & state garbage collection
- `packages/harness-core/src/harness_core/coordination/` — Team ledger (`work.sqlite3`), outbox, delivery
- `packages/harness-core/src/harness_core/leak/` — Secret & denylist scanner (`scan_tree`, `git`)
- `packages/harness-core/src/harness_core/creds.py` — Scoped ephemeral sealed credentials vault
- `packages/harness-core/src/harness_core/scale.py` — Advisory-only `scale-architect` hooks
- `packages/harness-cli/src/harness_cli/` — CLI entrypoints (`__init__.py`, `radar.py`, `t3_sync.py`, `onboarding.py`, `team.py`)
- `integrations/t3-delivery/` — T3 delivery client (`route.mjs`, `driver.mjs`, `install.py`)
- `skills/` — Validated cross-provider skills (`harness skills validate`)
- `evals/` — Behavioral eval cases & rubric runner (`evals/README.md`)

## Deep Docs (Load On Demand)

- Coordination & auto-forwarding: [docs/coordination.md](docs/coordination.md)
- T3 delivery bridge: [integrations/t3-delivery/README.md](integrations/t3-delivery/README.md)
- Leak & secret protection: [docs/protect-a-repository.md](docs/protect-a-repository.md)
- Skill authoring & sync: [docs/adding-a-skill.md](docs/adding-a-skill.md)
- Scale advisory hooks: [docs/scale.md](docs/scale.md)

## Release Gate (Before Refreshing Installed Runtime)

1. `uv run harness verify-changed <touched paths>`
2. `uv run harness land-check <touched paths>`
3. `uv run harness leak scan --range origin/main..HEAD`
4. `uv lock --check && uv run harness skills validate`
5. Build & verify wheels from clean `git archive HEAD`; confirm 0 `PreToolUse` entries and preserved provider trust.
