# Agent Harness — Repository Map

Keep this file short (~100 lines). Put deep specs in `docs/` and enforce recurring
invariants mechanically in `sensors.py` and `verify-changed`.

**What gets built next, and why:** [docs/plan.md](docs/plan.md), one page. A new part of the harness has to answer
its [five questions](docs/plan.md#five-questions-for-every-part), and nothing is built for one project only.

## Core Principles

- **Autonomy first.** Only the [agent shell check](docs/uncommitted.md) may block at `PreToolUse`, solely for proven loss of uncommitted work in a shared checkout. Warn on uncertainty. Provide fast
  mechanical backpressure; never lock out agents or force the owner to rescue a workflow.
- **One shared checkout, path-scoped work.** Commit and format by explicit path only
  (`git add -- <paths>`). Never `git add -A`, `git reset --hard`, or `git checkout -- .`.
- **Verify changed paths fast.** Run `harness verify-changed <paths>` during iteration
  and `harness land-check <paths>` before committing. Use clean `git archive` exports for
  release gates and `harness leak scan` before pushing.
- **No loops over rows.** Prove constant O(1) SQL / batched work at 1 vs. 1,000 items.
- **No tests to keep.** What people do every day is gone on the old and the new version beside each other: the [main ways](docs/ways.md),
  in `ways/`. Prove a change once by using it, and throw that proof away. New work of an agent or a person gets a line in a way.

## What The Machine Needs

- **Git 2.54.0 or newer** (`git --version`) and uv 0.13.7 or newer. If Git is older, update it yourself first:
  [commands for macOS and Ubuntu](README.md#what-the-machine-needs).

## Which Command When

**Project lead with captains** — Forward the owner's words to the responsible captain immediately. Keep owner contact, decisions across subjects, genuine escalations and authorized releases.
The captain owns analysis, code, writers, provider choices and checks. In a project without captains the lead keeps those duties.

- **Before new work:** `harness work place` says [who already holds it and which machine has room](docs/neighbours.md#before-a-thread-is-opened-harness-work-place).
- **Who does what, what waits for what and what comes next:** `harness desk graph`, [one screen for the whole project](docs/graph.md). With the name
  of a piece it shows that one with its captain and lead, and with `--waits` what stands still and who can do something about it now.
- **Before you open a ticket, or when a reader's report is there:** `harness work add FILE` puts each finding [into the ticket where it belongs](docs/work-tickets.md#what-was-found-harness-work-add).
- **Before you ask a person** for a password, a key or a fact: `harness vault list`. [They may have given it already](docs/vault.md).
- **Before you decide something again:** `harness memory find QUESTION` with [a few related words](docs/memory.md).
- **A new migration:** `harness migration next` gives [the number](docs/migrations.md). Never count yourself.
- **A heavy command:** `harness run --limit TIME -- COMMAND` waits for [room on this machine](docs/room.md).
- **On another machine, or longer than your turn:** `harness handed run` instead of `ssh … nohup`, `systemd-run` or a loop that waits for a file. [Its end comes back by itself](docs/handed-out.md).
- **A commit that isn't here:** `harness radar who --commit COMMIT --get` [brings it](docs/neighbours.md#a-commit-from-another-machine---get). Your own commits [go to one place by themselves](docs/commits.md).
- **Before a change of what the harness says to agents goes out:** `harness bench try` runs it [on work that really happened](docs/bench.md).
- **"Is it getting better?":** `harness numbers`, [this week against the week before](docs/numbers.md) for each project. `harness numbers why` when one got worse.
- **To use a change beside the version before:** `harness ways try BASE..TIP` lays out both, [with a copy of what is really there](docs/ways.md#both-versions-to-use-by-hand).
- **Before you hand in:** `harness reach` shows [where your rule may be missing](docs/reach.md). **To read a repair:** `harness reach --users BASE..TIP` names all that uses what it changed.
- **You have mended a mistake that a program could see:** `harness older rule RULE.yml` tries [your rule on your repair](docs/code-rules.md#a-rule-out-of-a-repair).
- **Ready, stuck, or a decision is needed:** `harness desk say` reaches [your captain or direct lead](docs/desk.md). "Ready" [brings the reader](docs/readings.md).
- **The owner asks "what is open?":** `harness desk open`, [in any thread](docs/owner-words.md).

## Where Code Lives

The first line of every module says what it is for:

```sh
git grep -n -m1 '^"""' -- '*/src/*.py'                     # all of them
git grep -n -m1 -i '^""".*migration' -- '*/src/*.py'       # one word
```

**Look there before you write a helper.** Much of it is the one place for its rule: text from outside, credentials, Git in somebody's
checkout, who hears of a thread, timers. Keep that first line true when you change what a module does. It is the only map.

- `packages/harness-core/` is the library, `packages/harness-cli/` the commands, and the other packages are smaller parts.
- `ways/` has the main ways.
- `skills/` has the skills for all providers.

## Deep Docs (Load On Demand)

- Readiness, cleanup and how a change gets onto the line: [docs/parity.md](docs/parity.md)
- The one map of a program, how good it is, its parts for a picture, and what happens in it from one end to the other: [docs/where.md](docs/where.md)
- Places a change may have forgotten, and who uses what it changed: [docs/reach.md](docs/reach.md)
- Where the pieces of a version meet, and who has to read that: [docs/seams.md](docs/seams.md)
- The main ways of a program, the old version beside the new one, and how a project names them: [docs/ways.md](docs/ways.md)
- Room for heavy work, and which machine has it: [docs/room.md](docs/room.md)
- Moving a thread or a project to another machine: [docs/move.md](docs/move.md)
- Models, their versions in use and task preferences: [docs/roster.md](docs/roster.md)
- Leak & secret protection: [docs/protect-a-repository.md](docs/protect-a-repository.md)
- Skill authoring & sync: [docs/adding-a-skill.md](docs/adding-a-skill.md)
- Daily text of what was said: [docs/history.md](docs/history.md)
- Rules for code as YAML, ours and a project's, and which comments may stay: [docs/code-rules.md](docs/code-rules.md)
- Scale advisory hooks: [docs/scale.md](docs/scale.md)
- Tickets, refused ticket calls, and what a ticket shows by itself: [docs/work-tickets.md](docs/work-tickets.md#what-happens-shows-on-the-ticket-by-itself)
- A ticket that a person marks and that starts its agent by itself: [docs/ticket-starts.md](docs/ticket-starts.md)
- Notes found by asking, and which of them still hold: [docs/memory.md](docs/memory.md)
- Everybody's migrations, what is red and what to do: [docs/migrations.md](docs/migrations.md)
- Who works where, on all machines, and how they are told: [docs/neighbours.md](docs/neighbours.md)
- Our own pull requests that are forgotten: [docs/pull-requests.md](docs/pull-requests.md)
- The one program that answers all hooks, what a step, a text and the start of a conversation cost, and how a new one goes in: [docs/listener.md](docs/listener.md)
- Messages that wait in T3's queue, who reads them and when: [docs/waiting-messages.md](docs/waiting-messages.md)
- A message to another machine that didn't get through, and why it comes once: [docs/kept-messages.md](docs/kept-messages.md)
- The desk of a lead, and what may interrupt them: [docs/desk.md](docs/desk.md)
- Who reads what is ready, how the verdict comes back, and known faults: [docs/readings.md](docs/readings.md)
- Who reads the end of a turn in the person's place, and what an agent hears then: [docs/reader.md](docs/reader.md)
- What is handed out and how its end comes back: [docs/handed-out.md](docs/handed-out.md)
- How finished work goes live by itself, and back if it is worse: [docs/live.md](docs/live.md)
- How our own Colophon goes live after a merge, and what waits for a person there: [docs/colophon-live.md](docs/colophon-live.md)
- What the owner has said, and what became of it: [docs/owner-words.md](docs/owner-words.md)
- The board for people, its page and what may stand there: [docs/board.md](docs/board.md)
- Passwords, keys and facts that a person gives once: [docs/vault.md](docs/vault.md)
- A finished walk on Colophon, and which files may go afterwards: [docs/walks.md](docs/walks.md)
- Every commit on one machine for all, what it is called there and who may take it: [docs/commits.md](docs/commits.md)
- Commits that Git loses while several fetch, and why to fetch with a name: [docs/git-packs.md](docs/git-packs.md)
- The copy of unfinished work, what never goes in and what the list says: [docs/copies.md](docs/copies.md)
- What is left of a clash: marks, and answers that Git fills in unasked: [docs/clashes.md](docs/clashes.md)
- Whose the disk is, when it is full and who hears of it: [docs/disk.md](docs/disk.md)
- What holds on every machine, and what each puts right by itself: [docs/everywhere.md](docs/everywhere.md)
- A project that nobody here knows, and what each part needs of one: [docs/needs.md](docs/needs.md)

## Release Gate (Before Refreshing Installed Runtime)

1. `uv run harness verify-changed <touched paths>`
2. `uv run harness land-check <touched paths>`
3. `uv run harness leak scan --range origin/main..HEAD`
4. `uv lock --check && uv run harness skills validate`
5. Run [the full set of checks](docs/release-check.md) on that exact commit on one of our own machines. GitHub starts nothing by itself. When all of it is green, fast-forward `main` to that commit and install only from it. `harness live go` does this step and the next one, and [takes back what is worse](docs/live.md#the-harness-itself).
6. Build and verify wheels from a clean `git archive HEAD`. After activating the installed launcher, [refresh registered hooks](docs/release-check.md#refresh-installed-hooks). Run [`harness hooks loss status`](docs/uncommitted.md) for the exact shell check, verify provider trust and delivery, and confirm zero other blocking registrations.
