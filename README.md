# Agent Harness

Agent Harness helps coding agents work in the same repository. It tells them when their changes overlap,
runs checks on the files they change and hands finished work to a reviewer.

You can also use the [skills](skills/) on their own with Claude Code, Codex or Antigravity.
T3 Code connects agents across threads. Colophon holds shared tickets and published pages.

## Quick start

To **install or upgrade**, run `uv run harness setup` in a clone of this
repository. It installs the committed version of `harness` and sets up
skills, role instructions and hooks for the agents it finds.
[Ask your agent](#let-your-agent-set-it-up) or [use a terminal](#set-up-from-a-terminal).

### What the machine needs

Use macOS, Linux or [Linux on Windows (WSL)](CONTRIBUTING.md#set-up).
Check both tools on the machine where your agent runs.

- **Git 2.54.0 or newer** (`git --version`). To install or update Git, use
  the commands for your system below or see the instructions for
  [macOS](https://git-scm.com/install/mac) or [Linux](https://git-scm.com/install/linux).
- **uv 0.13.7 or newer** (`uv --version`). [Install or update uv](https://docs.astral.sh/uv/getting-started/installation/).
  It gets Python and the packages for you.

```sh
# macOS with Homebrew
brew install git
```

```sh
# Ubuntu, including Ubuntu on WSL
sudo add-apt-repository ppa:git-core/ppa
sudo apt update
sudo apt install git
```

After installing either tool, check its version in a new terminal.

### Let your agent set it up

Sign in to an agent in T3 Code. Paste the [setup message](docs/setup-prompt.txt)
into a new chat. Replace `PASTE_URL_HERE` with the HTTPS or SSH address
under **Code** on GitHub. Leave credentials out of the address.
Your agent will show you the plan and wait for your approval.

The lead opens or reuses a visible T3 thread to forward your words to the
subject's captain, who gives each writer and independent reviewer a visible
thread and reserves hidden helpers for short, read-only questions.

### Set up from a terminal

**Upgrading?** Clone the new version as shown below to leave work in
progress alone. If you have a clean clone at the version you want,
open its folder and skip the clone step.

In a new, empty folder outside any repository, use the address from
**Code** on GitHub in place of `PASTE_URL_HERE`.

```sh
git clone PASTE_URL_HERE agent-harness
cd agent-harness
```

Run setup in the folder with this README. It shows the plan and asks
whether to continue.

```sh
uv run harness setup
```

For a preview only, use `uv run harness setup --dry-run`.

### What to approve

Check the version, any backup location and which old Harness hooks, rules
and programs the plan replaces. Keep personal rules, unrelated hooks and
disabled settings intact. If you can't tell who wrote a rule, leave it in
place and review the file. Never remove a program based on its name alone.

Press **Enter** to decline or type **y** to proceed. `--yes` skips the
question. Use it only for changes you already reviewed and approved.

### Use the installed command

After setup, put the installed command first in this shell.

```sh
export PATH="$HOME/.local/bin:$PATH"
command -v harness
harness --version
```

The path should be `~/.local/bin/harness` and the version should match
the preview. If the path differs, use `~/.local/bin/harness` directly.

Start a new agent session. If setup found no agent, open one and run
setup again. Handle sign-ins and any Codex `/hooks` review yourself.
Rerun setup after approval. Never paste secrets into chat.

A remote lead can ask you in T3 to review the need for [Vault access](docs/vault.md)
by describing the task, machine, project and duration. A chat reply grants
no access. Temporary access requires verifying the same lead on an enrolled
machine from request through use. Harness cannot do that yet. **No project**
also requires a verified assignment from you. Windows and WSL are separate
T3 environments. Running Harness in WSL cannot verify which Windows thread asked.

### Restore after an upgrade

Setup backs up existing rule and hook files before changing them.
In the folder printed after `Originals saved in`, `originals.json` maps
each saved file to its original path. Compare before copying a file back
so you keep later edits.

`Keeping the previous program in` names a separate folder. Its `release.json`
records the previous commit as `installed_revision`. Restoring the files and
program can still leave skills linked to the newer version. If the older
version supports setup, run `uv run harness setup --dry-run` in a clean clone
at that commit. Review the skill changes before running `uv run harness setup`.

## Optional checks and shared rules

Open your project in the same shell and run `harness brief`. For a list of commands, run `harness --help`.
Use `harness COMMAND --help` for options.

Before turning on commit checks, choose [which private names to protect](docs/protect-a-repository.md).
A rule for one project belongs in that repository. Use [general rules](docs/shared-rules.md) only for
instructions that apply across projects.

## Contribute

[Add a skill](docs/adding-a-skill.md) or [change the code](CONTRIBUTING.md#change-code).
Use fictitious names in examples. Keep private details, keys and tokens out of files, commits and pull requests.
