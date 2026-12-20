# Lean Shared Rules Draft (~73% smaller than 16.6 KB)

> **Purpose:** Ready-to-apply replacement for the 4 synced sections in `~/.claude/CLAUDE.md`
> (which `~/.local/share/claude-rules/sync_shared_rules.py` syncs to Codex `AGENTS.md` and
> Antigravity `GEMINI.md`).
>
> Follows the 2026 OpenAI / Anthropic / Theo progressive-disclosure pattern:
> keep universal invariants to ~65 sharp lines (~4.5 KB vs. 16.6 KB), let skills
> (`centaur`, `scale-architect`, `colophon`, `video-walkthrough`) carry domain checklists,
> and let mechanical tools (`harness verify-changed`, `harness land-check`, `harness radar`,
> `harness sensors`) enforce recurring rules automatically.

---

## One checkout per repository

- **Read local instructions first:** Read repo `AGENTS.md` and `CLAUDE.md` on start/resume; follow current owner decisions.
- **Edit in place, one shared checkout:** No worktrees (`isolation: "worktree"`, `git worktree add`), clones, or stale patch files unless explicitly authorized. Keep legacy worktrees intact unless landed/dropped by archived procedure.
- **Coordinate before colliding:** Use `harness radar` / `harness brief` to see active file owners. Before editing another active thread's file, steer it directly (`t3_thread_send(mode="steer")`; promote queued messages with `t3_queue(action="promote_to_steer")`; never wake settled threads).
- **Commit & format by path only:** Never `git add -A`, `git stash`, `git checkout -- .`, `git restore .`, `git reset --hard`, or `git clean`. Run `harness verify-changed <paths>` and `harness land-check <paths>` before committing.
- **Only the active lead pushes** (with owner authorization); helpers return commits/checks to the lead. Land one patch at a time and gate on a clean `git archive` export (delete temp exports afterward).
- **Migrations:** Lead assigns migration numbers/parents; single linear head required (`arch.alembic_multi_head`).
- **T3 Code PRs:** Use `ahrar-azmat` via checkout account pin (never switch global `gh` login). Branch from `upstream/main`, target `pingdotgg/t3code:main`, include repro + verification.
- **Model comparisons:** Check live public benchmarks matching task/version/effort/metric; keep private details out of searches; no unrequested benchmark trials.

## Engineering

- **Use installed skills on demand** instead of duplicating them here: `centaur` (before planning/editing/reporting/reviewing), `scale-architect` (data/cache/job/capacity changes), `colophon` (authorized uploads to `cloud-ahrar`, default `unlisted`), `video-walkthrough` (host Playwright/Chrome default; SmartPay always host, Drive `Smartpay Updates/Walks`).
- **Complete behavior, no silent scoping:** Cover error paths, edge cases, concurrency, and production scale. Unbounded work scales (async job, streaming, pagination, batching); hard limits require threat, measured sizing, config, loud 413/422/429 rejection, tests, and 80% alarm. Never defer scope via code comment.
- **Reuse, never rebuild:** Extend existing components/helpers/endpoints; variants are states, not second implementations. Minimal diffs, boring over clever.
- **Configurability before customization:** Model customer/org/role/jurisdiction/time variation as validated, DB-backed settings applied through shared code — no customer-specific branches (`arch.hardcoded_customer_branch`).
- **No loops over rows (`arch.n_plus_one_loop`):** Set-based SQL / batched I/O only; prove constant statement count at 1 vs. 1,000 items. Bounded writes, outbox/jobs for derived work, idempotent keys with `tenant_id`, no locks across network calls.
- **Host browser hygiene:** Fresh Playwright context per role; always close owned contexts/browsers in teardown; never kill shared services or existing user sessions.

## "Present" is not "supported"

- Type stubs, docs, and `hasattr` prove existence, not runtime support in the actual engine/mode (headful/headless, pooled/direct, sync/async).
- Probe swappable backends live in the real mode (calibrated red first). Re-audit callers and error classifiers after any engine/version/mode swap.
- Never silently swallow failures (`arch.silent_except`) or silently ignore accepted inputs; reject loudly or honor them.

## No new test databases

- Never create per-writer/agent databases (`createdb`, `CREATE DATABASE ... TEMPLATE`, `pg_restore` into new DBs, or test DB containers). Writers run typecheck/lint/build/unit checks; the lead deploys and tests in the shared QA environment.
