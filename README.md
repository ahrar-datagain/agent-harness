# agent-harness

Agent Harness lets many coding agents build the same software at the same time, on one computer or on
several, without losing each other's work and without calling something finished that nobody checked.

It works with Claude Code, Codex and Antigravity (Gemini), and has four parts:

- **One program, `harness`.** Agents and people type the same commands.
- **Small hooks inside each agent.** They tell it what it should know right now, for example that somebody
  else is changing the same function.
- **Skills.** Written instructions for jobs that come up again and again.
- **A record.** Which work is open, who has it, what was checked, what was decided.

Two other tools stand beside it. In [T3 Code](https://github.com/pingdotgg/t3code) people and agents talk,
one conversation per thread. Colophon keeps the tickets and the pages that are shared.

**New here?** Read [How it works](#how-it-works) from top to bottom, about ten minutes. Every command and what it is
good for stands in [Everything it offers](#everything-it-offers), and the instructions for agents in
[Skills](#skills). To try it, go to the [quick start](#quick-start).

## How it works

### The problems it solves

One agent on one task needs none of this. With ten or more at once, the same things go wrong every day:

| What goes wrong | What the harness does |
| --- | --- |
| Two agents change the same function and find out when they merge. | Tells both within seconds to about a minute, and gives each the address of the other. |
| Two agents take the same number for a database migration. | Shows everybody all migrations on all branches, and gives out the next free number. |
| An agent says "done", and nobody looked. | Says at the close what the word rests on: checks, an independent review, a walk through the running product. |
| Work sits on a branch that somebody then deletes. | Refuses to close an item while its work is missing on the published line, and names the commits. |
| An agent forgets everything when its conversation gets long or ends. | Keeps open work, decisions and the text of what was said where the next agent can find them. |
| One computer is overloaded while the others are idle. | Knows how much room each machine has, sends heavy jobs there and takes whole conversations along. |
| A key or a client's name ends up in a commit. | Checks what is about to be committed or pushed, and stops it. |

### Who does what

| Role | What they do |
| --- | --- |
| **Owner** | A person. Says what is wanted, decides what only a person can decide, and accepts the result. |
| **Lead** | One agent per project. Divides the work, reads every change, puts it together and publishes it. Nobody else does. |
| **Writer** | An agent with one bounded job, in a working copy of its own. Hands in a commit and its checks. |
| **Reviewer** | An agent that did not write the change and runs on **another provider's** model. Tries to break it, and answers "install" or "fix" with evidence. |

A second provider matters: models of one family tend to miss the same things.

### One piece of work, from request to done

```mermaid
flowchart LR
    A[Owner asks] --> B[Lead divides<br/>and looks who holds it]
    B --> C[Writer works<br/>in its own copy]
    C --> D[Checks of<br/>what changed]
    D --> E[Independent review]
    E -- fix --> C
    E -- install --> F[Lead lands it]
    F --> G[Whole check,<br/>release]
    G --> H[Walk through the<br/>running product]
    H --> I[Close]
```

1. **Look first.** `harness work place "Totals in the export" --files app/export.py` says who already changes
   that file, which machine has room, and prints the finished call to start a thread. It starts nothing itself.
2. **Start.** `harness work start` makes a work item and its ticket. `harness work spec` writes down what has to
   be true at the end, before anybody writes code.
3. **Write.** The writer usually works in a Git worktree, a second folder of the same repository with a branch of its
   own. Nobody shares files that are half done.
4. **Check.** `harness verify app/export.py` runs only the checks that belong to the changed files. The result is
   tied to the exact content, so nobody has to run it twice for the same files, and it counts for nothing else.
5. **Hand in.** `harness work submit` names the commit that is meant.
6. **Review.** `harness consult` picks a reviewer from another provider and writes the brief for it. What the
   reviewer finds goes back to the same writer.
7. **Land.** Only the lead does this, one change at a time: `harness land BRANCH`. It shows what would happen and
   changes something only with `--apply`.
8. **Release.** All that landed is checked together, on exactly the commit that goes out.
9. **Walk through it.** For anything a person can see, an agent goes through the running product in a real browser
   and checks the promised results. `harness ui publish` turns the recording into a page.
10. **Close.** `harness work done` prints one of three words:

| Word | What it means |
| --- | --- |
| `CERTIFIED` | Every promised point rests on evidence a machine produced, and an independent judge passed this exact content. |
| `VERIFIED, not certified` | The close is in order, but a named part of that is missing. The answer says which, and how to supply it. |
| `CLOSED-UNVERIFIED` | Closed on purpose without it, with a written reason. Nobody can take it for checked later. |

### How agents hear of each other

Agents don't read a board. After an edit, a command or a new message, the hook gives them one or two lines if
there is something to know:

```
Same place, another thread: "Export by batch" on big (running) also changes total in app/export.py (backend).
Write to it only if your lines meet: t3_thread_send(…)
```

- **They settle it with each other** and ask the lead only for a decision.
- **Only what matters is said.** Two threads that share something small in a large project are listed in
  `harness radar`, not interrupted.
- **Every machine knows it.** The machines exchange their lists directly, and any of them may be switched off.

The same way, whoever writes a database migration sees which ones come before it, which others are being
written, and which number is free (`harness migration`). For things that only one may do at a time there are
locks (`harness lock`).

More: [who works where](docs/neighbours.md) · [migrations](docs/migrations.md)

### Several machines as one

- **`harness machines`** shows which machine has room.
- **`harness run --cores 4 --memory 6 --limit 20m -- COMMAND`** waits until there is room, starts the command and
  ends all of it at the limit. With `--on any --commit REV` that commit goes to a machine that has room. Releases
  go first. (Linux)
- **`harness move thread --to big`** takes a conversation to another machine, with its branches, its
  unsaved changes and its notes. If anything goes wrong before it leaves, both machines are as before.

More: [room for heavy commands](docs/room.md) · [moving](docs/move.md)

### What it remembers

| Question | Command | What it holds |
| --- | --- | --- |
| Where does everything stand? | `harness brief` | Ten lines at the start of a session |
| What is open, and who has it? | `harness work status` | Work items and their tickets |
| What did we decide, and why? | `harness memory find "export format"` | Short dated notes, and which of them still hold |
| Who said what, word for word? | `harness history find "export format"` | Every conversation as plain text, one file per day, with secrets removed |
| How does the next agent take over? | `harness work handoff` | A short packet for a new session |

All of this stays on your own machines. Tickets and published pages are on Colophon.

### What stops you, and what only tells you

The harness informs. It doesn't lock agents out of their work, because one wrong lock can stop everybody. A few
things do say no, each at a point where the damage would be hard to undo:

- **A push or commit with a key or a private name in it**, where [protection](docs/protect-a-repository.md) is on.
- **A close that would leave work behind**, or that lacks a proof the project demands.
- **A landing that fails its checks** or clashes with the line.
- **A migration number**, if it isn't certain which one is free.

A refusal says why and what to do next. If the harness doesn't know something, it says "I don't know"
instead of guessing.

### How the harness itself is changed

The same way. A writer builds one part, a reviewer from another provider tries to break it, and the lead reads all
of it. Then about 16,000 tests run on our own machines, and the installation is rehearsed on a copy. A checked
version goes onto every machine at once, and each keeps a way back to the version before. GitHub runs
nothing by itself. More: [release check](docs/release-check.md).

### Where things are

| Place | What is there |
| --- | --- |
| `packages/harness-cli`, `packages/harness-core` | The program: the commands, and what they do |
| `skills/` | The skills |
| `integrations/t3-delivery/` | The connection to T3 Code |
| `docs/` | One page per subject, with all details |
| `tests/`, `packages/*/tests/` | Tests, [at most 100 files](docs/release-check.md#at-most-100-test-files) |
| `AGENTS.md` | The map of the code, for agents and developers |
| `.harness.toml` in **your** project | What your project demands: who reviews, which proofs, which files are ignored |
| `~/.config/agent-harness` | Settings of this machine, such as the list of other machines |
| `~/.local/state/agent-harness` | The record of this machine |

### Words you will meet

| Word | Meaning |
| --- | --- |
| **Thread** | One conversation with one agent in T3 Code. |
| **Worktree** | A second folder of the same Git repository, on another branch. |
| **Work item** | One piece of work with its ticket, its promised results and its proofs. |
| **The line** | The published branch, usually `main`. |
| **Landing** | Putting a finished change onto the line. |
| **Receipt** | The record that a check ran, on exactly which content, and how it ended. |
| **Sensor** | A fast check for one kind of mistake, such as a database query inside a loop. |
| **Walk** | Going through the running product step by step, with pictures or a video as proof. |
| **Hook** | A small program that an agent calls by itself, for example after every edit. |

## Everything it offers

This is the whole list, by what you want to do. Agents use nearly all of it by themselves. You don't have to learn a
command: say what you want, and the agent finds it. `harness --help` and `harness COMMAND --help` have every option.

### What happens by itself

Once it is set up, nobody has to think of these. The hooks act at fixed moments, take a fraction of a second as a rule,
and never keep an agent from working.

| When | What the agent gets |
| --- | --- |
| **A session starts** or goes on after a break | Ten lines: branch, open work, who else is here, what a cut-off conversation has to know again |
| **A person or another agent writes** | What is new and concerns this agent: messages, decisions, migrations before and after its own |
| **A file was edited** | Who else changes the same place, and whether the lines would clash. A warning if the edit holds a known mistake |
| **The same step fails again and again** | A hint that it goes round in circles, and what to try instead |
| **The conversation gets too long** and is shortened | What was in progress is saved before and handed back after |
| **A thread arrives from another machine** | Its last answer, what nobody has answered yet, where its code and notes are |
| **Something is committed or pushed** | A check for keys and private names, where that protection is on |
| **Every night** | All conversations of the day as plain text, with secrets removed, where that is switched on |

### Dividing work and bringing it to an end

| Command | What it offers |
| --- | --- |
| `harness work place "WHAT" --files PATH` | Before a thread is opened: who already works on it, where it could collide, which machine has room, and the finished call to start it |
| `harness work start` | One work item, bound to its ticket, its thread and its branch. Works without a connection too, and catches up later |
| `harness work spec` | What has to be true at the end, as numbered promises. Changing them later leaves a trace |
| `harness work prove` · `waive` | Evidence for one promise · a written exception that ends by itself |
| `harness work context` | For an agent that is new to the task: promises, affected routes, data shapes, callers and tests in one packet |
| `harness work submit` | Hands in an exact commit and its checks |
| `harness work done` | Closes, says what the close is worth, and refuses if work would be left behind |
| `harness work handoff` | A short packet so that a new session goes on where this one stops |
| `harness work status` · `sync` | What is open · sends what waited for a connection |
| `harness task` | A small list of tasks with "this one waits for that one", without any ticket system |
| `harness team` | For a lead: who owes what, corrections that have to reach everybody, and handing over the lead |

### Checking code

| Command | What it offers |
| --- | --- |
| `harness verify PATH…` | Format, lint, types and exactly the tests that belong to the changed files. The result is remembered for this exact content, so nobody runs it twice. A test known to be shaky gets one more try, and that is said |
| `harness land check PATH…` | The same before a commit, with collisions, locks and migrations. `--strict` believes only tests that were compared with the commit |
| `harness sensors PATH…` | Finds mistakes that tests miss, without running anything: a database query inside a loop, an error that is swallowed, a special case for one customer, two migrations that both claim to be the last, [the marks of a clash](docs/clashes.md) that nobody has solved |
| `harness routes` | All addresses of a web application (FastAPI, Next.js, Express, Hono) and what they take and return, read from the code without starting it. `--check-callers` finds calls from the frontend to an address that no longer exists. `harness land check` names by itself those that a change has broken |
| `harness candidate` | Puts all accepted work together before it is published, and says which exact commit to test and which to release |
| `harness eval` | Turns a bug that was fixed into a permanent check, so that it cannot come back unseen |
| `harness stats` | What the checks caught, how long they take, which tests are shaky |

### Having it judged by somebody else

| Command | What it offers |
| --- | --- |
| `harness consult` | Picks a reviewer of another provider than the author and writes the brief: the change, its callers, the rules of the project, what was promised |
| `harness consult --mode second-opinion` | The same for a plan or a problem nobody gets out of |
| `harness consult --mode evaluate` | An independent judge for the finished product. Without one no close is `CERTIFIED` |
| `harness roster` | Which models are there, how each did on this kind of work here, and which version is in use. A new version is tried first, and a person can always go back |

### Screens and walks

| Command | What it offers |
| --- | --- |
| `harness ui routes` · `specs` | Which pages a change affects · which design belongs to them |
| `harness ui capture` | Pictures of these pages as a visitor gets them, next to the design |
| `harness ui walkthrough` | Goes through the running product in a real browser and compares what it finds with what was promised, numbers and units included |
| `harness ui publish` | Puts a finished walk with its pictures and videos on a page, reads every file back, and says which local copies can go |
| `harness ux` | Measures how many steps and corrections a task takes, before and after a change |

### Putting it together

| Command | What it offers |
| --- | --- |
| `harness land BRANCH` | For the lead: shows what landing a branch would do. With `--apply` it does it. On request it runs the tests of the branch first and puts its migrations behind those that landed meanwhile |
| `harness migration` | Every migration on every branch and machine, what doesn't fit, and the next free number, which is given out only once |
| `harness lock` | For things only one may do at a time, such as a deployment. A lock ends by itself after its time, so nobody waits for an agent that is gone |

### Who works where, on all machines

| Command | What it offers |
| --- | --- |
| `harness radar` | Who works on what in this project, and what collides |
| `harness radar who PATH` · `threads` | Who changes this file · every open thread on every machine |
| `harness radar who --commit COMMIT` | Whose is this commit: where it was made, on which branches it is, who handed it in and which landing brought it. A refused close names the command |
| `harness machines` | Which machine has room now, what runs there, who waits |
| `harness run -- COMMAND` | Waits for room, runs the command with a limit on time, processors and memory, and ends everything it started. `--on any` takes a machine that has room. `--tests --parts 14` cuts a test set into parts of equal length and gives one verdict. (Linux) |
| `harness move thread` | Takes a conversation to another machine with its branches, open changes and notes. If it can't go, everything stays as it was |
| `harness move project` | Sets a whole project up on another machine, also one of several repositories |

### Remembering

| Command | What it offers |
| --- | --- |
| `harness brief` | Where everything stands, in ten lines |
| `harness memory find` · `add` · `retire` | What we know and decided, with dates. A note that no longer holds is marked and not lost |
| `harness history find` | What was said, word for word, in T3, Codex and Claude. `forget` removes a conversation for good |
| `harness decision` · `records` | Decisions of a project · a private handoff that opens on another device |

### Keeping secrets in

| Command | What it offers |
| --- | --- |
| `harness leak protect` | Checks every commit and push of a repository for keys, tokens and private names, and stops it. A person can approve a single exception |
| `harness leak scan` | The same check on request, for files or a range of commits |
| [`harness vault`](docs/vault.md) | Keeps what a person has given once: passwords, keys and facts. Every agent that may uses them by name, on every machine, and none of the hidden ones is shown |
| `harness creds` | Keeps a password or key for an agent and gives it to one command, without ever printing it. One that nobody uses for 90 days is deleted |

### Keeping it tidy and healthy

| Command | What it offers |
| --- | --- |
| `harness doctor` | Is everything set up here, and what is missing? |
| `harness disk` | Who has taken the disk of this machine, what nobody claims, and in how many days it is full. Whoever begins a session there hears of it in time |
| `harness gc` | What is left over: finished worktrees, merged branches, dead locks. It only lists them. `--fix` removes what is certain to be merged |
| `harness skills` · `rules` | Links the skills for all three agents · checks the shared rules |
| `harness onboard` · `t3-sync` | Points this machine to this copy · repairs the connection after T3 Code was updated |
| `harness guard` · `scale` · `compact` · `hooks` | Optional helpers, each switched on by itself. [What they do](#optional-checks-and-shared-rules) |

### What works with what

| | Claude Code | Codex | Antigravity (Gemini) |
| --- | --- | --- | --- |
| All commands and skills | yes | yes | yes |
| Start of a session, edits, new messages | yes | yes | yes |
| Saving the state before a long conversation is shortened | yes | no | no |

**You can use a part of it.** The skills work alone. The checks (`verify`, `sensors`, `leak`) need only Git. Messages
between threads, `move` and the list of all threads need T3 Code. Tickets and published pages need Colophon, and
without it work items stay on your machine.

**What it is not.** It writes no code itself and decides nothing that is yours. It doesn't replace your own tests: it
picks them, runs them and remembers the result. It is no wall against somebody who wants to get around it.

## Skills

Each **skill** is a folder with a `SKILL.md` file that tells the agent when to act, what to do and how to check the
result. Most of them work without the rest of the harness too.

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
| [Move Thread](skills/move-thread/SKILL.md) | “Move this thread to the other machine.” | Take a conversation with its branches, open changes and notes to another machine. |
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

### What the machine needs

| | Version | If it is missing or older |
| --- | --- | --- |
| Git | **2.54.0 or newer** (`git --version`) | See below |
| uv | 0.13.7 or newer (`uv --version`) | [Install uv](https://docs.astral.sh/uv/getting-started/installation/). It brings Python 3.15 itself |
| System | macOS or Linux, on Windows the [Linux inside it](CONTRIBUTING.md#set-up) | |

**An agent that sets this up checks both first and updates Git itself.** Many systems come with an older Git. With
that, some commands refuse, such as closing work or proving it ([which parts, and why](docs/protect-a-repository.md#which-git-it-needs)).

```sh
# macOS, with Homebrew. A new terminal has to find this one first: `which git`
brew install git

# Ubuntu, also inside Windows: Git's own package source
sudo add-apt-repository -y ppa:git-core/ppa
sudo apt update
sudo apt install -y git
```

For other systems see [Git's own page](https://git-scm.com/install/linux). Afterwards `git --version` has to say 2.54.0 or
newer. If a command asks for a password, the agent shows it to you, and you run it.

Git can lose a commit that several threads fetch at the same moment. One line in your Git settings prevents that for
commits with a name: `git config --global repack.packKeptObjects true`. The harness doesn't set it for you. `harness doctor`
says when it's missing ([why, and how to take it back](docs/git-packs.md)).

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

Expect `ok: 14 skills` or more. Private names require a [local list](docs/adding-a-skill.md#check-for-private-names).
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
| Keep all unfinished work of a machine as text that anyone can open, and bring a piece of it back. | `harness copies` | [A copy of unfinished work](docs/copies.md) |
| Find the places that a change may have forgotten, before somebody else reads it. | `harness reach` | [Where else does it have to hold?](docs/reach.md) |
| Put a finished walk on Colophon and learn which files may be deleted here. | `harness ui publish FOLDER --subject NAME --check` | [Walks on Colophon](docs/walks.md) |
| Give a password, a key or a fact once, for every agent and machine. | `harness vault` | [The vault](docs/vault.md) |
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
