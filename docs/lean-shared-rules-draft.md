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
- **The lead chooses where each writer works (owner, 2026-12-21: "is the lead not able to understand when to launch agent with what context"):** A reference, not a rule. Shared checkout: one writer or a few on separate files, a short unit, work others must see at once, anything numbered against the current line, every read-only job. T3-made worktree (`isolation: "worktree"` / `workspaceStrategy: "worktree"`, from the current line): several writers in one area, a long or risky unit, a throwaway experiment, or when the main checkout must stay untouched. Never a hand-made copy, clone, export or `git worktree add` for a writer, and never a patch pinned to an older base. The active Lead stays on the canonical root checkout as the single merge, release, and migration-numbering gate (`harness land`). Keep multi-repo workspaces as a plain non-git container folder (sibling git repos, never nested `.git` inside `.git`).
- **Nothing left behind (owner, 2026-12-21: cleanup is necessary; "make sure we always match origin"):** A worktree comes back only through the lead's landing step. When a unit closes, its worktree, branch, stashes and uncommitted edits are gone and the main checkout matches origin. A workspace holding leftovers that no live thread owns is not ready (`harness radar`, `harness gc`, the `checkout-audit` skill).
- **Hand off at safe intervals (owner, 2026-12-21):** A lead hands off before its thread grows too long to work well, and only at a safe point: a group of units closed, nothing in flight unaccounted for, no lock or migration slot held, checkout matching origin. Write the handoff with the `lead-handoff` skill and `harness work handoff`, start a fresh lead from it, then settle the old thread.
- **Coordinate across worktrees and shared checkouts:** `harness radar` and `harness brief` unify claims, locks, and migrations across all worktrees of the same repo. Before editing a file claimed by another active thread, steer it directly (`t3_thread_send(mode="steer")`; promote queued messages with `t3_queue(action="promote_to_steer")`; never wake settled threads).
- **Commit & format by path only:** Never `git add -A`, `git stash`, `git checkout -- .`, `git restore .`, `git reset --hard`, or `git clean` in a shared checkout. Run `harness verify-changed <paths>` and `harness land-check <paths>` before committing.
- **Only the active lead pushes** (with owner authorization); helpers return commits/checks to the lead. Land one patch at a time via `harness land` and gate on a clean `git archive` export (delete temp exports afterward).
- **Migrations & singleton locks:** Reserve revision numbers via `harness migration next` and deploy slots via `harness lock acquire`; single linear head required (`arch.alembic_multi_head`, `arch.alembic_untracked_parent`).
- **T3 Code PRs:** Use `ahrar-azmat` via checkout account pin (never switch global `gh` login). Branch from `upstream/main`, target `pingdotgg/t3code:main`, include repro + verification.
- **Model comparisons:** Check live public benchmarks matching task/version/effort/metric; keep private details out of searches; no unrequested benchmark trials.

## Engineering

- **Use installed skills on demand** instead of duplicating them here: `centaur` (before planning/editing/reporting/reviewing), `scale-architect` (data/cache/job/capacity changes), `colophon` (authorized uploads to `cloud-ahrar`, default `unlisted`), `video-walkthrough` (host Playwright/Chrome default; SmartPay always host, Drive `Smartpay Updates/Walks`).
- **Complete behavior, no silent scoping:** Cover error paths, edge cases, concurrency, and production scale. Unbounded work scales (async job, streaming, pagination, batching); hard limits require threat, measured sizing, config, loud 413/422/429 rejection, tests, and 80% alarm. Never defer scope via code comment.
- **Reuse, never rebuild:** Extend existing components/helpers/endpoints; variants are states, not second implementations. Minimal diffs, boring over clever.
- **Configurability before customization:** Model customer/org/role/jurisdiction/time variation as validated, DB-backed settings applied through shared code — no customer-specific branches (`arch.hardcoded_customer_branch`).
- **No loops over rows (`arch.n_plus_one_loop`):** Set-based SQL / batched I/O only; prove constant statement count at 1 vs. 1,000 items. Bounded writes, outbox/jobs for derived work, idempotent keys with `tenant_id`, no locks across network calls.
- **Independent cross-provider reviews & second opinions:** Route code reviews and stuck-loop or high-risk second opinions to a different provider than the author via `delegate_task` (`harness consult`, honoring workspace model allowlists), giving the reviewer full read-only codebase/architecture access, repo docs, callers, and requirement context instead of an isolated diff.
- **Default-route visual proof for UI changes:** Before landing UI route/layout changes, capture bare default routes (no query-param escape hatches) against the linked Colophon design spec via `harness ui capture`, attach the screenshots to `harness consult --visual` for multimodal review, and gate landings with `harness land --require-visual`.
- **Contract-bound QA walkthrough & independent evaluation before Done:** For feature/UI/data changes, pin non-trivial acceptance criteria & invariants (`harness work spec`), pull structural orientation via `harness work context`, verify the live deployed revision with typed assertions (`harness ui walkthrough`), and obtain independent cross-provider evaluator approval (`harness consult --mode evaluate`) before `harness work done` — never self-certify or mark unverified work Done.
- **Host browser hygiene:** Fresh Playwright context per role; always close owned contexts/browsers in teardown; never kill shared services or existing user sessions.

## "Present" is not "supported"

- Type stubs, docs, and `hasattr` prove existence, not runtime support in the actual engine/mode (headful/headless, pooled/direct, sync/async).
- Probe swappable backends live in the real mode (calibrated red first). Re-audit callers and error classifiers after any engine/version/mode swap.
- Never silently swallow failures (`arch.silent_except`) or silently ignore accepted inputs; reject loudly or honor them.

## No new test databases

- Never create per-writer/agent databases (`createdb`, `CREATE DATABASE ... TEMPLATE`, `pg_restore` into new DBs, or test DB containers). Writers run typecheck/lint/build/unit checks; the lead deploys and tests in the shared QA environment.
