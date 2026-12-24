# agent-harness

Share instructions that work across coding agents. Each **skill** is a folder
with a `SKILL.md` file that tells the agent when to act, what to do and how to
check the result.

| Skill | Try saying | What to expect |
| --- | --- | --- |
| [Centaur](skills/centaur/SKILL.md) | “Trace why this customer sees the wrong result.” | Find the first divergence from a working case. Check evidence throughout a task. |
| [Council](skills/council/SKILL.md) | “Run council on this diff. Report only.” | Three independent providers review one target. Only a direct request for council starts it. |
| [Session Retro](skills/session-retro/SKILL.md) | “Compare these two retrospectives. Are we repeating the same mistakes?” | A private comparison with coverage, limits and a reusable prompt. |
| [Lead Handoff](skills/lead-handoff/SKILL.md) | “Prepare a handoff for the next lead.” | Reconcile active work, missing changes, owners and acceptance. A draft transfers no authority. |
| [Release Status](skills/release-status/SKILL.md) | “Did this fix reach users?” | Trace the change through source, checks, deployment and observed behavior. |
| [Query Cost](skills/query-cost/SKILL.md) | “Does this search scale to 1,000 items?” | Compare whole-operation counts with actual work inside the query. |
| [Scale Architect](skills/scale-architect/SKILL.md) | “Can this workflow handle ten times the traffic on the same build?” | Trace the complete operation, find its first limit and test a change against agreed budgets. |
| [Hook Adapter](skills/hook-adapter/SKILL.md) | “Adapt this Claude Code hook for Codex and Antigravity.” | Compare triggers, preview provider settings and flag behavior that needs a different design. |
| [Checkout Audit](skills/checkout-audit/SKILL.md) | “What could we lose if we sync this checkout?” | Identify local work, possible patch matches and unknowns before a change. |
| [Stakeholder Brief](skills/stakeholder-brief/SKILL.md) | “Make this a one-page client brief.” | Draft a document separating verified behavior, proposals and open decisions. |
| [Walkthrough](skills/walkthrough/SKILL.md) | “Record the whole export workflow and check for split-second UI glitches.” or “Can a reviewer finish the task without help and tell which records changed?” | Plan, build, record, review and deliver a walk through a task. A full role-aware recording, frame review, a comparison of effort and recovery, and verified delivery when requested. |

Council uses Centaur to check findings. It needs three eligible providers
and consumes review quota. Session Retro and Query Cost include optional
offline tools for Python 3.10 or later. Checkout Audit has a manual procedure
and an optional Git helper that uses the harness environment. Walkthrough
includes [isolated Playwright recording](skills/walkthrough/references/record.md)
and [local frame analysis](skills/walkthrough/references/review-frames.md).
It replaces Video Walkthrough and Workflow UX. For one version their old names
still lead to it.

Use the project's existing settings for branches, environments, budgets,
tools and document destinations. No skill requires a particular hosting
service. See [examples and boundaries](docs/skill-checks.md).

Installing skills links their folders and leaves your agent settings alone.
You can also turn on [optional checks and shared rules](#optional-checks-and-shared-rules).

## Quick start

### Let your agent set it up

1. Install T3 Code and sign in to one agent on its **Welcome** page.
2. Open a new T3 chat and paste the entire [setup message](docs/setup-prompt.txt).
3. Replace `PASTE_URL_HERE` with the HTTPS or SSH address from **Code**
   on GitHub, without credentials. Press **Send**.

Your agent gets the repository, links the skills and reports what it could
verify. You approve installing uv if needed and handle sign-ins yourself.
Never paste a password, key or sign-in code into chat.

### Set up from a terminal

[Get the repository and tools](CONTRIBUTING.md#set-up). From the folder
containing this README, on the machine where your agent runs, enter

```sh
uv sync --frozen
uv run harness skills validate
uv run harness skills install --dry-run
```

Expect `ok: 11 skills` or more. Private names require a [local list](docs/adding-a-skill.md#check-for-private-names).
The preview lists links for detected agents. If none appear, set up an agent
and preview again. To install all skills, run

```sh
uv run harness skills install
```

Expect `installed` or `already installed`. Start a new chat and ask your
agent to use `centaur` to check a claim.

Links reflect edits immediately. After pulling changes, rerun install
to link new skills and remove links to retired ones.

**Moving or copying the repository?** Run `uv run harness onboard` in the
new folder to redirect the links. A skill found only in the old copy keeps
its link. If you delete that copy, run the same command in the remaining
one to remove stale links. [Check the messages](docs/adding-a-skill.md#common-problems).

## Optional checks and shared rules

For ongoing work with several agents, [set up project coordination](docs/coordination.md).
`harness team catch-up` shows outstanding work and `harness team board --save`
creates a private interactive handover. Use `harness team plan` to preserve
the requested outcome and the evidence it needs. A recurring cleanup plan
identifies obsolete material and its callers without removing anything.
Use `harness team impact TOPIC` to follow a correction through its consumers,
from notice to application and independent verification.
The optional workspace hooks restore context and can pause edits on stale work.
Lead terms default to 24 hours. An accepted handover keeps existing job identities.

Choose each separately. Run `uv run` commands in the harness folder. After a wheel installation, [refresh registered hooks](docs/release-check.md#refresh-installed-hooks) through the installed launcher.
For project commands, [put the command on your path](docs/protect-a-repository.md) and open your project.

| What you get | Start here | Guide |
| --- | --- | --- |
| Check workspace policy, reviewer selection and walkthrough settings. | `harness doctor --workspace .` | [Workspace policy](docs/workspace-policy.md) |
| Review team instructions before adding them to your agents’ personal files. | `uv run harness rules show` | [Shared rules](docs/shared-rules.md) |
| Stop an agent from staging or discarding everyone’s changes in a shared checkout. | `uv run harness guard show` | [Git guard](docs/guard.md) |
| Resume a private handoff across devices and check exact media versions. | `uv run harness records --help` | [Private work records](docs/work-records.md) |
| See deadlines, pick up a ticket and review the exact output a teammate used. | `uv run harness tk brief --help` | [Deadlines and handoffs](docs/ticket-context.md) |
| Find missing ticket criteria, evidence and local links. | `uv run harness tk coverage --help` | [Ticket coverage](docs/ticket-context.md#review-a-queue) |
| Pause agent edits until the assigned ticket and its discussion are current. | `uv run harness hooks ticket add --help` | [Require a current ticket](docs/ticket-guard.md) |
| Check and restore approved project inbox and pre-tool hooks across agent profiles. | `uv run harness hooks status` | [Workspace hooks](docs/workspace-hooks.md) |
| Get local scale reminders after relevant prompts, edits and session recovery. | `"$HOME/.local/bin/harness" scale show` | [Scale checks and hooks](docs/scale.md) |
| Measure user journeys and review page changes across providers. | `uv run harness ux --help` | [Measured journeys and evidence](docs/ux.md) |
| Keep working state across compactions and get advice at logical points. | `"$HOME/.local/bin/harness" compact show` | [Compaction checkpoints](docs/compact.md) |
| Run heavy commands without asking other agents for a turn. | `harness machines` | [Room for heavy commands](docs/room.md) |
| Take a T3 thread or a project to another machine. | `harness move` | [Move to another machine](docs/move.md) |
| Put a finished walk on Colophon and learn which files may be deleted here. | `harness ui publish FOLDER --subject NAME --check` | [Walks on Colophon](docs/walks.md) |
| Store user-supplied credentials or vault references with 90-day inactivity expiry. | `uv run harness creds status` | [Continuity and credentials](docs/coordination.md#continuity-standby-and-credentials) |
| Check commits and pushes for private names and keys in one project. | `harness leak protect --dry-run` | [Repository protection](docs/protect-a-repository.md) |
| Approve and record local tests on committed files. | `harness project propose` | [Project setup](docs/project.md) and [checks and status](docs/checks.md) |
| Create tickets or find private text copies saved during an outage. | `uv run harness tk projects --local` | [Tickets and offline files](docs/tickets.md) |

## Contribute

- [Add a skill](docs/adding-a-skill.md) walks through a working example,
  a trial in your own agent and a pull request.
- [Contribute code](CONTRIBUTING.md#change-code) explains the automated checks
  and review process.
- [Shared rules](team/rules.md) describe how to choose roles and effort.

Never include real names of people, teams, clients, projects, servers or
accounts, or any keys or tokens. Use `acme` and `example` in examples.
