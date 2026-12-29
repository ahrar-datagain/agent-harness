# Agent Harness

Project leads with captains forward the owner's words to the responsible captain immediately.
Assign one for new subjects. Captains direct and verify work. Without captains the lead does both.

After [setup](README.md#what-the-machine-needs), find commands with `harness --help` and `harness COMMAND --help`.
Search [docs](docs/) with `git grep -il 'topic' -- docs/`. For replaying agent instructions see `harness bench --help`.
Before adding a helper, run [`harness where "what you need"`](docs/where.md). For file summaries use `harness where --files` if listed in help.

- New parts must work across projects and answer the [five questions](docs/plan.md#five-questions-for-every-part).
- Only the shell check may block at `PreToolUse`, solely for proven loss of uncommitted work in a shared checkout. Warn when uncertain.
- Batch calls, including SQL. Prove equal counts for 1 and 1,000 items.
- Compare old and new in use. Add new workflows to the [main ways](docs/ways.md) in `ways/`. Keep no tests.

Format and commit by path only. Run `harness verify-changed PATHS` as you work and `harness land-check PATHS` before committing.
Hand in for independent review with `harness desk say --ready`. Never merge by hand.
Only the project lead with the owner's authorization may push or [release](docs/live.md) after [checking the exact commit](docs/release-check.md) on our machines.
