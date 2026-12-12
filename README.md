# agent-harness

Share instructions that work across coding agents. Each **skill** is a folder
with a `SKILL.md` file. It tells an agent when to use the skill, what to do
and how to check the result. For example, [centaur](skills/centaur/SKILL.md)
asks the agent to check its assumptions against evidence before acting.

**Skills work today.** You can write, check and install them. The automatic
checks under [packages](packages/) are still being built. Nothing switches
them on in your agent. Installing skills adds no hook (a command that runs
automatically) and changes no settings.

## Quick start

[Get the repository and tools](CONTRIBUTING.md#set-up) if you need them.
Open a terminal in the folder containing this README. Use the same machine
and user account that run your agent.

```sh
uv sync --frozen
uv run harness skills validate
uv run harness skills install --dry-run
```

The first command prepares a local Python environment in `.venv`. The
second checks the skills. Expect `ok: 1 skill` if you have only `centaur`,
or a higher count if more skills have shipped.
Without a [private list](docs/adding-a-skill.md#check-for-private-names),
it checks for common secrets and tells you it skipped private names.

The last command previews the links for Claude Code, Codex, Antigravity and
existing T3 Code Antigravity profiles. It installs nothing. If no agent is
found, set one up first and repeat the preview. If the destinations look
right, run this once to link **all** the skills in this checkout.

```sh
uv run harness skills install
```

Look for `installed` or `already installed` for each skill and agent. If you
see `left alone`, read the reason on that line. The installer preserves
unrelated folders with the same name.

Start a fresh conversation and ask the agent to use `centaur` to check a
claim. It should identify evidence it would need.

Keep this folder where it is. The links point here, so even uncommitted edits
can affect your agent. Pulling changes updates linked files. Run the install
command again for newly added skills.

## Contribute

- [Add a skill](docs/adding-a-skill.md) walks through a working example,
  a trial in your own agent and a pull request.
- [Contribute code](CONTRIBUTING.md#change-code) explains the automated checks
  and review process.
- [Shared rules](team/rules.md) describe how to choose roles and effort.

Never include real names of people, teams, clients, projects, servers or
accounts, or any keys or tokens. Use `acme` and `example` in examples.
