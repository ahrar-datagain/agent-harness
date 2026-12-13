# agent-harness

Share instructions that work across coding agents. Each **skill** is a folder
with a `SKILL.md` file. It tells an agent when to use the skill, what to do
and how to check the result. For example, [centaur](skills/centaur/SKILL.md)
asks the agent to check its assumptions against evidence before acting.
Ask for [council](skills/council/SKILL.md) to get three independent
reviews from different AI providers.
Use [session-retro](skills/session-retro/SKILL.md) to turn selected chats
or an existing usage report into a private retrospective. For example,
“Use session-retro on this conversation. Where did we lose time, and
what should I put in the next brief?”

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

Expect `ok: 3 skills` or more. Private names require a [local list](docs/adding-a-skill.md#check-for-private-names).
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

Choose each separately. Run the first two commands in the harness folder.
For the third, [put the command on your path](docs/protect-a-repository.md) and open your project.

| What you get | Start here | Guide |
| --- | --- | --- |
| Review team instructions before adding them to your agents’ personal files. | `uv run harness rules show` | [Shared rules](docs/shared-rules.md) |
| Stop an agent from staging or discarding everyone’s changes in a shared checkout. | `uv run harness guard show` | [Git guard](docs/guard.md) |
| Check commits and pushes for private names and keys in one project. | `harness leak protect --dry-run` | [Repository protection](docs/protect-a-repository.md) |
| Approve and record local tests on committed files. | `harness project propose` | [Project setup](docs/project.md) and [checks and status](docs/checks.md) |
| Connect to an existing ticket service. | `uv run harness tk --help` | [Ticket setup](docs/tickets.md) |

## Contribute

- [Add a skill](docs/adding-a-skill.md) walks through a working example,
  a trial in your own agent and a pull request.
- [Contribute code](CONTRIBUTING.md#change-code) explains the automated checks
  and review process.
- [Shared rules](team/rules.md) describe how to choose roles and effort.

Never include real names of people, teams, clients, projects, servers or
accounts, or any keys or tokens. Use `acme` and `example` in examples.
