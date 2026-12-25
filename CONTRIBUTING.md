# Contributing

A skill belongs here if someone in another repository could use it.
Keep project-specific instructions in that project's own repository.
Read the [existing skills](skills/) first. If one already covers the job,
improve it there.

Keep private information out of files, examples, comments, branch names,
commit messages and pull requests. Never include names of people, teams,
clients, projects, servers or accounts. Use `acme` or `example`. Never include
keys or tokens. [Check for private names](docs/adding-a-skill.md#check-for-private-names)
locally and review the changes yourself before sharing them.

## Set up

Using T3 Code? Follow [Let your agent set it up](README.md#let-your-agent-set-it-up)
with the [setup message](docs/setup-prompt.txt). Once setup succeeds, open
the repository folder and continue with [Add a skill](#add-a-skill) or
[Change code](#change-code). For manual setup, follow the steps below.

Use macOS or Linux. On Windows, use Windows Subsystem for Linux (WSL).
Run the commands and your agent inside the same Linux environment.
You'll need access to this repository on GitHub, Git 2.54.0 or newer
([how to get it](README.md#what-the-machine-needs)) and [uv](https://docs.astral.sh/uv/getting-started/installation/)
0.13.7 or later. uv manages Python and the packages this repository uses.

If you already have a local copy, open its top folder and skip the clone.
Otherwise, open the repository on GitHub. Under **Code**, copy the HTTPS
or SSH address you normally use with Git. In an empty folder, replace
`PASTE_URL_HERE` with that address.

```sh
git clone PASTE_URL_HERE agent-harness
cd agent-harness
```

Run the remaining commands in the folder containing `README.md`, `packages/`
and `skills/`.

```sh
uv sync --frozen
uv run harness skills validate
```

uv prepares `.venv` with Python 3.15 and the versions in `uv.lock`.
Expect `ok: 11 skills` or more. A new machine may skip private names.
Fix errors before editing.

If you set `CLAUDE_CONFIG_DIR` or `CODEX_HOME`, use a full path or start
with `~/`. Codex reads skills from `~/.agents/skills` even with a custom
`CODEX_HOME`. See [agent folders](docs/adding-a-skill.md#try-it-in-your-agent).

## Add a skill

Start at [Create a branch](docs/adding-a-skill.md#create-a-branch) to write,
check, try and submit a skill.

## Change code

Start from an up-to-date `main` with no local edits. Create a branch (your
own line of changes). Replace `example-change` with a short description.

```sh
git switch -c example-change
```

Git should say it switched to the new branch. Edit the relevant package
under `packages/`. A change needs no test of its own. If it is worth one, write it
into a test file that is there: there are
[at most 100](docs/release-check.md#at-most-100-test-files), and one more stops
every test. From the top folder, run the checks below. Nothing runs by itself on a pull request.

```sh
uv lock --check
uv sync --frozen
uv run --no-sync harness skills validate
uv run --no-sync ruff check
uv run --no-sync ruff format --check
uv run --no-sync pyright
uv run --no-sync pytest
```

**No test may touch the real folders of the person who runs it.** `conftest.py` in the top folder gives each test a home
of its own and refuses a call, or the start of a program, that would reach the real ones. Without that file a run does
not start: the environment has a small plugin of ours for it (`tests/own_home`). So:

- Run tests in the project, or in a complete copy of it (`git archive`). Never with `--noconftest`.
- "Missing required plugins: harness-tests-home" means that the environment is older than this. Run `uv sync --frozen`.
- Give a program that a test starts the test's environment (`os.environ | {…}`), or at least a `HOME` of the test.
- What a service does that a test starts, nobody sees: `systemd-run` gives it the real home. If the harness's settings
  changed during a run, the run is red at its end and names the file.

The lock check verifies the dependency versions. The sync step installs
them. The remaining commands check skills, code quality, formatting and
types, then run the tests. Expect no errors, no files needing formatting
and no failed tests. Stop at the first failure, fix it and rerun the checks.
The [workflow](.github/workflows/ci.yml) lists the full set, for Linux. A maintainer
runs that set on our own machines before a change goes to `main`.

## Open a pull request

**Never push directly to `main`.** Every change goes through a pull request.
A pull request asks a maintainer to review and merge your branch into
`main`. It needs green checks and approval from one maintainer.

For a code change, replace the example paths, message and branch
below with your own. For a skill, use the [worked commands](docs/adding-a-skill.md#submit-the-change).

```sh
git status --short
git add -- path/to/change
git diff --cached
```

Check the file list before staging. Read the staged changes before committing.
Only your intended files should appear. Then commit and publish the branch.

```sh
git commit -m "Cover the example change and its failure case"
git push -u origin example-change
```

Git prints the commit ID, then reports that your branch tracks the one on GitHub.

On GitHub choose **Pull requests → New pull request**. Set the base to
`main` and compare it with your branch. Check **Files changed**, fill in the
template and choose **Create pull request**. Request a maintainer's review.
[CODEOWNERS](CODEOWNERS) currently assigns no reviewers automatically.

Reviewers check whether the change is reusable, keeps private details out,
and works as described. Give them a small example they can repeat.
Address feedback on the same branch. Repeat the checks, commit
your fixes and push again. The pull request updates automatically. After
the checks pass and review is complete, a maintainer can merge it.
