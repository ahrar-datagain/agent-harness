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

## What The Machine Needs

- **Git 2.54.0 or newer** (`git --version`) and uv 0.13.7 or newer. If Git is older, update it yourself first:
  [commands for macOS and Ubuntu](README.md#what-the-machine-needs). With an older Git `harness work done` and
  `harness work prove` refuse.

## Daily Core CLI

- `harness brief` — Compact (<10-line) situational brief for session start / handoff
- `harness radar [threads | who PATH | who --commit COMMIT | pulls [leave|again URL]]` — Live claims, collisions and advisory hooks in this checkout, and [who works where](docs/neighbours.md) on all machines. Whoever changes the same place as another thread is told by itself, with the address. Of a commit: where it was made and lies, who handed it in and which landing brought it. With `--get` [it comes here](docs/neighbours.md#a-commit-from-another-machine---get) from whichever machine. It also names [our own pull requests that somebody has forgotten](docs/pull-requests.md) and [threads whose messages wait in T3's queue](docs/waiting-messages.md)
- `harness desk [say|answer|take|close|take-over]` — [One line for each unit on the desk of its lead](docs/desk.md), and the three things that interrupt: your word is needed, somebody is stuck, or "don't"
- `harness desk [plan|stop|go-on]` — [From "ready" to the reader and back](docs/readings.md): the lead names a reader once, "ready" is answered with the finished call, and T3's record of the child brings the verdict. Three rounds at most
- `harness handed [run --on MACHINE -- COMMAND | show | stop | begin | end | hooks]` — [What you hand out comes back by itself](docs/handed-out.md): how it ended, its last line, and one list of all that is out. Instead of `ssh … nohup`, `systemd-run` and every loop that waits for a file
- `harness desk [open|note]` — [What the owner has said and what became of it](docs/owner-words.md). `open` answers the owner's "what is open?" in any thread of the project
- `harness desk board [publish|on|off]` — [How far each piece of work is, for people](docs/board.md), on a private page that renews itself. One sentence for people from whoever builds it: `harness desk say --people "…"`
- `harness work [place|start|status|spec|prove|waive|context|handoff|verify|submit|land|done|sync|config]` — [Who already holds what new work is about, and which machine has room](docs/neighbours.md#before-a-thread-is-opened-harness-work-place), and the unified Colophon work-item lifecycle with versioned acceptance contracts, structural Context Pack, offline sync, and proof-gated completion
- `harness verify [PATH ...]` (alias: `verify-changed`) — Fast path-scoped sensors + lint + typecheck + mapped tests with Tree-SHA receipts and 1x flaky-test quarantine retry
- `harness land [check PATH ... | --ff-only --apply | <branch> --apply [--keep] --check-callers --require-proof --require-walkthrough]` (alias: `land-check`) — Pre-landing check & Lead landing pipeline with receipt reuse, Alembic re-chaining, and safe post-land cleanup
- `harness lock [status|list|acquire|release|prune]` — Atomic cross-worktree singleton resource locks
- `harness migration [status [--all] | next | give | release | mark-landed]` — [Everybody's migrations](docs/migrations.md) on every line, branch and worktree, what does not fit, the next free number, and those that a person has given out. Each agent reads its own part at the start of a turn
- `harness doctor [--workspace PATH] [--fix]` — Environment, skills, T3 bridge, and workspace readiness audit
- `harness routes [--repo R] [--ref SHA] [--filter Q] [--schema] [--check-callers]` — Zero-boot pure AST route, payload schema, and FE↔BE caller drift resolver
- `harness ui [publish|routes|specs|capture|attach|walkthrough|record|record-walkthrough|status]` — Default-route visual proof, sandboxed live QA walkthroughs with typed unit-aware assertions, and independent evaluator receipts
- `harness consult [PATH ...] [--from COMMIT] [--mode review|second-opinion|evaluate] [--visual] [--walkthrough-receipt ID] [--context TEXT]` — Opposite-provider reviewer/evaluator target (`delegate_task` JSON), persisted dispatch ID, & architecture/visual-grounded brief
- `harness roster [resolve INSTANCE/LINE --effort TIER | advise --kind KIND] [--max-age-hours N] [--json]` — List T3 models, resolve a line or inspect [task preferences and evidence](docs/roster.md). Warn after 24 hours or enforce an explicit age limit.
- `harness roster [versions | upgrade | use | back | pin | release | allow | noted]` — Which version of each model line is [in use here](docs/roster.md#the-version-in-use), what is on trial, and how a person changes it
- `harness run --limit TIME [--cores N --memory GB --disk GB --for release|hand-in|check] [--on MACHINE|here|any|all --commit REV --tests --parts N] -- COMMAND` / `harness machines [--set-up]` — Start a heavy command once this machine, or another one, has [room for it](docs/room.md), and show who has room now
- `harness disk [--owner TEXT | look | clean | hourly | cleaned]` — [Who has taken the disk of this machine](docs/disk.md), what nobody claims, how much came in a week and when it is too full. Whoever begins a session there is told in time, also of a clean-up that has removed nothing for days. `clean` clears leftovers of tests and agents from `/tmp`
- `harness move [thread --to MACHINE | project FOLDER --to MACHINE | back | finish]` — Take a [T3 thread or a project to another machine](docs/move.md) with its conversation, code, open work and notes, and show what stands where
- `harness copies [write [PROJECT…] | status | back PROJECT NAME --to FOLDER]` — Keep [all unfinished work of this machine](docs/copies.md) as text that anyone can open, without secrets, and a list that says what is missing, and bring a piece of it back into a clone
- `harness reach [BASE..TIP] [--top N]` — The places most like those that a piece of work has changed, where its rule may have been forgotten. [Look at them before you hand in](docs/reach.md). With `START..END --pieces FILE` it is the order for whoever reads [where the pieces of a version meet](docs/seams.md)
- `harness stats [--all] [--days N] [--flaky]` — Local scoreboard (per-rule AST self-heal, verify p50/p95 + receipts, flaky quarantine, watchdog nudges, Colophon & cross-provider review coverage)
- `harness memory [find|add|retire|status]` — What we know or have decided, as [dated notes](docs/memory.md): a few pointers for a question and its related words, a note recorded in one call, one that no longer holds replaced or retired where it is, with a way back
- `harness vault [list|give|sort|run|worked|read|take-out|back|uses|keeper]` — What a person has [given once](docs/vault.md): passwords, keys and facts, used by name on all machines and never shown. Look here before you ask a person
- `harness eval [run|list|add-case --from-git-fix PATH [--commit REV]]` — Calibrate sensor/rubric evals and turn real fixes into permanent regression cases
- `harness gc [--worktrees] [--branches] [--check] [--fix [--scratch]]` — Continuous hygiene audit (expired claims, dead git locks, `/dev/shm`, rule bloat, merged worktrees & branches)
- `harness commits [status | send | service]` — [Every commit goes to one place by itself](docs/commits.md), on all machines: what has arrived there, and what has not with the reason
- `harness history [find|status|write|forget|nightly]` — What was said in T3, Codex and Claude as plain text, one `.txt` per conversation and day, brought up to date every night, with secrets replaced and a search over all of it
- `harness t3-sync [--check | --apply]` — Self-healing T3 delivery bridge for the installed T3 version

## Where Code Lives

- `packages/harness-core/src/harness_core/radar.py` — Shared-checkout Radar DB, brief, `land_check`, advisory hooks
- `packages/harness-core/src/harness_core/receipts.py` — Deterministic Tree-SHA verification & blind-review receipts + flake tracking
- `packages/harness-core/src/harness_core/colophon_tickets.py` — Direct Colophon CLI ticket client with leak gating & project discovery
- `packages/harness-core/src/harness_core/work.py` — Unified work-item lifecycle, versioned acceptance contracts, proof attempts/waivers, shared completion gate, and bounded Colophon outbox sync
- `packages/harness-core/src/harness_core/ticket_marks.py` — Which work item has the contract of a ticket, said on the ticket for all machines
- `packages/harness-core/src/harness_core/context_pack.py` — Single-pass structural Context Pack (`harness work context`) with blob-SHA symbol cache and leak-screened `handoff`
- `packages/harness-core/src/harness_core/line_versions.py` — What is known of each version of a model line, what people said, and the one answer to which is used, worked out each time (`version_evidence.py`: which runs count for a version; `version_trials.py`: one look, which finds what passed and what failed, and what a person can do; `version_news.py`: what a look found, said at each session start until a person answers)
- `packages/harness-core/src/harness_core/watchdog.py` — Lightweight (<20ms) retry-loop, edit-churn & workspace-bloat watchdog
- `packages/harness-core/src/harness_core/routes.py` — Zero-boot pure AST route & prefix resolver (`--ref` git-tree support)
- `packages/harness-core/src/harness_core/ui_proof.py` — Default-route UI impact mapper, query-param trap detector, isolated Chrome/Playwright visual proof & Colophon spec side-by-side comparison
- `packages/harness-core/src/harness_core/consult.py` — Cross-provider architecture-grounded & multimodal review/second-opinion router
- `packages/harness-core/src/harness_core/change_shown.py` — What a reader gets to see of a change, from where its branch began, with what is missing named
- `packages/harness-core/src/harness_core/sensors.py` — Fast architectural AST/static sensors (`arch.*`)
- `packages/harness-core/src/harness_core/telemetry.py` — Bounded local telemetry & scoreboard (`harness stats`)
- `packages/harness-core/src/harness_core/memory/` — Notes found by asking: whose they are and who reads them (`stores.py`), one look at them and which still hold (`ask.py`), what may leave (`sharing.py`); `shared_notes.py` brings the machine-wide ones to [all machines](docs/memory.md#on-all-machines)
- `packages/harness-core/src/harness_core/tasks.py` — Lightweight Beads-style task graph (`harness task`)
- `packages/harness-core/src/harness_core/evals_api.py` — Failure-to-eval calibration & capture (`harness eval`)
- `packages/harness-core/src/harness_core/verify.py` — Changed-files-only verification loop with receipt reuse
- `packages/harness-core/src/harness_core/land.py` — Deterministic Lead landing pipeline for worktree branches
- `packages/harness-core/src/harness_core/landings.py` — Which commit each landed source became, read by landing and the unit board (`landed_sources.py`: what is still there of one, and when a command that removes it may be printed)
- `packages/harness-core/src/harness_core/who_has.py` — What Git and the store say of a commit, as a list without a conclusion (`tests/check_who_has.py` counts on how many collected days it leads to whoever made it)
- `packages/harness-core/src/harness_core/locks.py` — Atomic cross-worktree singleton locks & the reservations of migration numbers
- `packages/harness-core/src/harness_core/migration_map.py` — The one map of all migrations, read from Git (`migration_view.py`: what one agent sees of it, without Git, at a turn; `migration_giver.py`: one machine gives the numbers and all others ask it)
- `packages/harness-core/src/harness_core/neighbours.py` — Who changes the same place, on all machines: what a hook reads and a person is shown (`threads.py`: T3's open threads; `own_changes.py`: what a branch has made itself, and where; `neighbours_look.py`: one look at this machine; `neighbours_list.py`: the list and what is told once; `neighbours_clash.py`: whether the lines of two clash; `neighbours_meet.py`: the exchange; `neighbours_place.py`: where new work belongs; `stays.py`: whether the harness was exchanged since a process began)
- `packages/harness-core/src/harness_core/waiting.py` — Messages that wait in T3's queue: shown to their thread between two steps, explained to whoever sent one, and counted for all machines
- `packages/harness-core/src/harness_core/desk.py` — What lies on the desk of a lead, on whichever machine, and what a thread reads of it between two steps (`waiting.BESIDE` is the one place for that; `stopped.py`: who has stopped without a word, and who is woken for it)
- `packages/harness-core/src/harness_core/who_hears.py` — Who hears of a thread now, and how: after a move or a hand-over, if the lead is settled, stopped or waits for a person, and when the owner's phone rings ([the table](docs/desk.md#who-hears-of-a-thread)). Nobody works that out themselves
- `packages/harness-core/src/harness_core/readings.py` — Which commit a reader has or had, and what it said of it: `read_of` for whoever asks if a commit was read, `stop_of` for whoever goes on by itself
- `packages/harness-core/src/harness_core/board.py` — How far each piece is, worked out from the desk, the readings, the list of each version and the commit that is out (`board_page.py`: what people see of it; `board_send.py`: only over a version of its own, private, never in a quiet time; `board_timer.py`: every ten minutes)
- `packages/harness-core/src/harness_core/words.py` — What became of each word of the owner: which ones have no note, what comes back after a summary, and how the list goes along with a thread that moves
- `packages/harness-core/src/harness_core/handed.py` — What was handed out and how it ended: the service that says its own end, the way back, and the clock at whoever handed it out (`handed_turns.py`: threads that say themselves that their turn has ended)
- `packages/harness-core/src/harness_core/pulls.py` — Our own forgotten pull requests: who hears of one, and the words (`pulls_ask.py`: the one question a day to GitHub, and what counts as forgotten)
- `packages/harness-core/src/harness_core/history.py` — One run of the daily text, what holds wherever it is cut off, and forgetting (`history_t3.py`, `history_sessions.py`: what the sources hold; `history_rules.py`: what counts as said; `history_days.py`: the files, which are only added to; `history_known.py`: a secret named once goes everywhere; `history_state.py`: settings and the one state file; `history_find.py`: search and status; `history_night.py`: is it kept up, the line at session start, the timer; `user_timer.py`: what any nightly run needs from systemd)
- `packages/harness-core/src/harness_core/screen.py` — Text from outside (branch and file names, titles, what another machine says), made fit for a line, for a command to paste and for `--json`
- `packages/harness-core/src/harness_core/calm_git.py` — Git in a checkout where somebody works: all that Git would start there (hooks, filters, watchers, diff and signature programs), switched off
- `packages/harness-core/src/harness_core/credential_text.py` — The one rule for credentials in text that people and agents write (`secret_files.py`: the one list of file names that say that a file holds secrets)
- `packages/harness-core/src/harness_core/room.py` — Who may start heavy work here; `run_service.py` holds and ends each run
- `packages/harness-core/src/harness_core/disk.py` — In how many days the disk is full, and the words about it (`disk_look.py`: one look at all folders and whose they are; `disk_night.py`: the hourly run; `disk_clean.py`: what may go from the temporary folder by itself; `disk_cleaners.py`: what programs that clean up say of themselves; `disk_said.py`: the one line that anybody hears, also from another machine)
- `packages/harness-core/src/harness_core/trip.py` — A run on another machine: `content.py` proves what ran, `results.py` what the tests say, `machines.py` who may go, `spread.py` shares one set between several
- `packages/harness-core/src/harness_core/move.py` — A thread that moves: the record, the way there and back (`move_there.py`: the other end, sent along; `move_code.py`: its code on this side; `move_t3.py`: the one request to T3; `move_rest.py`: what is still open afterwards goes on by itself; `move_entry.py`: whether the old entry in T3 can go; `move_projects.py`: whole projects and the table)
- `packages/harness-core/src/harness_core/copies.py` — The copy of unfinished work: one run, and what holds wherever it ends (`copies_pieces.py`: what counts as unfinished; `hidden_files.py`: changes that `git status` was told not to show; `copies_allowed.py`: the one rule for what may go along, and `open_file.py` the one way to read an open file; `copies_compare.py`: which lines changed; `copies_text.py`: what people read; `copies_back.py`: the way back)
- `packages/harness-core/src/harness_core/shared.py` — The one place for the commits of all machines: which it is, who may talk to it, and what a commit is called there (`shared_git.py`: the one way in which commits are handed out and taken in; `shared_send.py`: what goes and when; `shared_take.py`: how the place takes it; `shared_wake.py`: what a hook does; `shared_service.py`: the service for commits from a shell)
- `packages/harness-core/src/harness_core/shared_get.py` — A commit from another machine, by its number: ask the shared place, bring it here, prove that it is whole (`shared_give.py`: the other end, which decides who gets what)
- `packages/harness-core/src/harness_core/reach.py` — Relatives of the changed places, found by the rare names in the code. Its figures are measured, and whoever changes the order measures again
- `packages/harness-core/src/harness_core/seams.py` — Which pieces of a version meet, also after they were moved, and what the reader of only those places gets
- `packages/harness-core/src/harness_core/gc.py` — Workspace & state garbage collection
- `packages/harness-core/src/harness_core/clash_left.py` — What is left of a clash: marks in a file, and answers that Git fills in unasked
- `packages/harness-core/src/harness_core/git_packs.py` — Git's setting against lost commits, and names whose commit is missing
- `packages/harness-core/src/harness_core/coordination/` — Team ledger (`work.sqlite3`), outbox, delivery
- `packages/harness-core/src/harness_core/leak/` — Secret & denylist scanner (`scan_tree`, `git`)
- `packages/harness-core/src/harness_core/vault.py` — What a person has given once, as everybody asks for it, here or on the machine that keeps it (`vault_list.py`: the list and every question it answers; `vault_rules.py`: kinds, settings, and which project asks; `vault_origin.py`: where a repository comes from; `vault_store.py`: where the values lie sealed; `vault_take.py`: what a person types into a card or a message goes in by itself; `vault_keeper.py`: one command that lets one machine keep it for all; `masked.py`: what a command prints is cleaned; `creds.py`: a store of its own for one machine, and the files for one command)
- `packages/harness-core/src/harness_core/scale.py` — Advisory-only `scale-architect` hooks
- `packages/harness-cli/src/harness_cli/` — CLI entrypoints (`__init__.py`, `radar.py`, `t3_sync.py`, `onboarding.py`, `team.py`)
- `integrations/t3-delivery/` — T3 delivery client (`route.mjs`, `driver.mjs`, `install.py`)
- `skills/` — Validated cross-provider skills (`harness skills validate`)
- `evals/` — Behavioral eval cases & rubric runner (`evals/README.md`)

## Deep Docs (Load On Demand)

- Readiness, cleanup and local landing: [docs/parity.md](docs/parity.md)
- Coordination & auto-forwarding: [docs/coordination.md](docs/coordination.md)
- Places that a change may have forgotten, how good the list is and what it can't see: [docs/reach.md](docs/reach.md)
- Where the pieces of a version meet, and who has to read that: [docs/seams.md](docs/seams.md)
- T3 delivery bridge: [integrations/t3-delivery/README.md](integrations/t3-delivery/README.md)
- Leak & secret protection: [docs/protect-a-repository.md](docs/protect-a-repository.md)
- Skill authoring & sync: [docs/adding-a-skill.md](docs/adding-a-skill.md)
- Daily text of what was said: [docs/history.md](docs/history.md)
- Scale advisory hooks: [docs/scale.md](docs/scale.md)
- Work items, required ticket fields and refused ticket calls: [docs/work-tickets.md](docs/work-tickets.md)
- What a close is worth and who is independent of an item: [docs/work-close.md](docs/work-close.md)
- Notes found by asking, and which of them still hold: [docs/memory.md](docs/memory.md)
- Everybody's migrations, what is red and what to do: [docs/migrations.md](docs/migrations.md)
- Who works where, on all machines, and how they are told: [docs/neighbours.md](docs/neighbours.md)
- Our own pull requests that somebody has forgotten: [docs/pull-requests.md](docs/pull-requests.md)
- Messages that wait in T3's queue, who reads them and when: [docs/waiting-messages.md](docs/waiting-messages.md)
- The desk of a lead, and what may interrupt them: [docs/desk.md](docs/desk.md)
- Who reads what is ready, and how the verdict comes back: [docs/readings.md](docs/readings.md)
- What is handed out and how its end comes back: [docs/handed-out.md](docs/handed-out.md)
- What the owner has said, and what became of it: [docs/owner-words.md](docs/owner-words.md)
- The board for people, its page and what may stand there: [docs/board.md](docs/board.md)
- Passwords, keys and facts that a person gives once: [docs/vault.md](docs/vault.md)
- A finished walk on Colophon, and which files may go afterwards: [docs/walks.md](docs/walks.md)
- Every commit on one machine for all, what it is called there and who may take it: [docs/commits.md](docs/commits.md)
- Commits that Git loses while several fetch, and why to fetch with a name: [docs/git-packs.md](docs/git-packs.md)
- The copy of unfinished work, what never goes in and what the list says: [docs/copies.md](docs/copies.md)
- What is left of a clash: marks in a file, and answers that Git fills in unasked: [docs/clashes.md](docs/clashes.md)
- Whose the disk is, when it is full and who hears of it: [docs/disk.md](docs/disk.md)

## Release Gate (Before Refreshing Installed Runtime)

1. `uv run harness verify-changed <touched paths>`
2. `uv run harness land-check <touched paths>`
3. `uv run harness leak scan --range origin/main..HEAD`
4. `uv lock --check && uv run harness skills validate`
5. Run [the full set of checks](docs/release-check.md) on that exact commit on one of our own machines. GitHub starts nothing by itself. When all of it is green, fast-forward `main` to that commit and install only from it.
6. Build and verify wheels from a clean `git archive HEAD`. After activating the installed launcher, [refresh registered hooks](docs/release-check.md#refresh-installed-hooks), confirm zero blocking registrations and verify provider trust.
