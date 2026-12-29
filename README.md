# Agent Harness

Agent Harness helps coding agents work in the same repository. It tells them when their changes overlap,
runs checks on the files they change and hands finished work to a reviewer.

You can also use the [skills](skills/) on their own with Claude Code, Codex or Antigravity.
T3 Code connects agents across threads. Colophon holds shared tickets and published pages.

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
commits with a name: `git config --global repack.packKeptObjects true`. The installation sets it for you
([why, and how to say no](docs/git-packs.md)).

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

To run checks in another repository, use the installed `harness`
launcher if your machine has one. Otherwise, from the harness checkout, put its command on this shell’s path.

```sh
export PATH="$PWD/.venv/bin:$PATH"
```

Open your project in the same shell and run `harness brief`. For a list of commands, run `harness --help`.
Use `harness COMMAND --help` for options.

Before turning on commit checks, choose [which private names to protect](docs/protect-a-repository.md).
A rule for one project belongs in that repository. Use [general rules](docs/shared-rules.md) only for
instructions that apply across projects.

## Contribute

[Add a skill](docs/adding-a-skill.md) or [change the code](CONTRIBUTING.md#change-code).
Use fictitious names in examples. Keep private details, keys and tokens out of files, commits and pull requests.
