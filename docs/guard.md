# Keep an agent from taking a colleague’s changes

When two people or agents use the same checkout, `git add -A` can stage both
sets of edits. The optional Git guard stops that shell call before it runs
and tells the agent how to commit by path. Git in your own terminal stays
unchanged. This helps prevent accidents. Anyone who can edit the files
or run a script can still bypass it.

## Preview and add

Open the agents you use once, then [set up the harness](../CONTRIBUTING.md#set-up).
In the harness folder on the machine that runs the agents, enter

```sh
uv run harness guard show
uv run harness guard add --dry-run
```

Check both the destinations and the script. Each eligible agent gets one
`PreToolUse` entry for its shell tool. The preview prints the shared script
once. Neither preview starts Codex or checks trust. The hook uses this
checkout and its Python interpreter, so keep both in place.

| Agent | Default file | What to check |
| --- | --- | --- |
| [Claude Code](https://code.claude.com/docs/en/hooks) | `~/.claude/settings.json` | Sessions must load user settings and have hooks enabled. |
| [Codex](https://learn.chatgpt.com/docs/hooks) | `~/.codex/hooks.json` | Codex must report the entry enabled and trusted. |

An agent helping with setup must show the preview and wait for the
person’s explicit yes before running `guard add`. If the preview looks
right, run

```sh
uv run harness guard add
```

This applies to both available agents. It appends after existing entries.
When checking trust, `add` and `status` start Codex, which may create its normal startup files.
Running it again keeps an identical entry in place. Setup, `doctor` and
`onboard` never add it for you.

**If Codex asks for trust**, the entry has been written but cannot run yet.

1. In a terminal open `codex` using the same account home. Enter `/hooks`.
2. Select **PreToolUse** and press **Enter**. Find the user entry marked
   `agent-harness-guard-v1`. Check the displayed path against the preview.
3. Press **t** on that entry only. Pressing it on the event can trust other
   entries too. Press **Esc** twice. Start fresh agent sessions.
4. Back in the harness folder, check the result.

```sh
uv run harness guard status
```

Look for **registered** for Claude Code and **enabled and trusted** for
Codex. The check asks the [Codex app server](https://learn.chatgpt.com/docs/app-server)
about this working directory. It cannot certify what an already running
session loaded. An identical entry in the same position can retain trust.
A change to the command or its path may require another review.

### A separate account home

[T3 with Claude Code](https://github.com/pingdotgg/t3code/blob/main/docs/user/providers-claude.md)
and [T3 with Codex](https://github.com/pingdotgg/t3code/blob/main/docs/user/providers-codex.md)
use these same files unless you gave an account its own home.
In that case use its actual full path for every step. For example, for
an existing Codex home at `$HOME/example`, run

```sh
CODEX_HOME="$HOME/example" uv run harness guard show
CODEX_HOME="$HOME/example" uv run harness guard add
```

Use that same `CODEX_HOME` when you open Codex and check status. For
Claude Code the variable is `CLAUDE_CONFIG_DIR`. The other agent still
uses its usual home unless you set both variables.

## What the agent sees

The guard can list up to five changed paths when one Git status call
answers within a second. Only the person or agent doing the work knows
which paths belong to it. Replace `<your files>` with those paths.
The examples below explain decisions. Do not run the refused commands.

| Rule | Stops | What to do instead |
| --- | --- | --- |
| `add`, `commit` | Staging everything with `-A`, `-u`, `--all`, `.`, `..`, `:/`, `:(top)` or `*`, committing with `-a` or a sweeping path | Stage new files with `git add -- <your files>`. Use `git commit -m 'describe the change' -- <your files>` so a colleague’s staged work stays out. During a merge stage resolutions by name and review the index before a plain commit. |
| `reset`, `restore`, `checkout` | `reset --hard`, a broad checkout or restore, forced checkout or switch, including `switch --discard-changes` | Review `git diff HEAD` first. Restore a specific file only when you own its changes. |
| `clean` | Forced clean without a specific path | Preview with `git clean -nd` and choose only your paths. |
| `stash` | Everything except `list`, `show` and `create`. The stash is shared even across linked worktrees. | Inspect a committed file with `git show HEAD:src/a.py` or unpack `git archive HEAD` into a new empty folder. |
| `push` | Forcing or deleting `main`, `master` or the branch identified by the remote’s local symbolic HEAD, including forced matching branches and pruning with an all-branches wildcard, `--all` or `--branches` | Push to a new topic branch. The guard checks local references without contacting the remote. |

Named paths and folders pass, including `git add -A -- src/a.py`,
`git checkout -f -- src/a.py` and `git clean -f -- build/example`.
Dry runs and interactive patch selection for add and restore pass.
In a linked worktree, add and commit pass too. The other rules still apply.

The guard recognizes literal commands after `cd`, `git -C`, common wrappers
such as `timeout`, and nested shell commands, including process substitutions
like `<(…)` and `>(…)`. Mentioning a command in a
message is fine. Backticks in double quotes actually execute a command.
Use single quotes or put the message in a file.

## Allow one rule in one repository

In the harness folder, put this installation on your terminal’s path.

```sh
export PATH="$PWD/.venv/bin:$PATH"
```

In that same terminal open the shared project. To allow the stash rule
there, run the following yourself. Check the printed repository and type
`yes` only if you intend to allow all stash operations there.

```sh
harness guard allow stash
harness guard status
```

An exception applies to your agent shells in that repository, including
its linked worktrees. It persists until revoked, even across a reinstall.
Use one rule name from the table. Both `guard allow` and `guard revoke`
accept `switch` as a second name for `checkout`. Either name changes
the rule for both commands, and status lists it as `checkout`.
To reverse the stash example, confirm again.

```sh
harness guard revoke stash
harness guard status
```

Both changes require a terminal and refuse known agent sessions.

## Remove or repair

In the harness folder preview removal, then remove the entries you added.

```sh
uv run harness guard remove --dry-run
uv run harness guard remove
```

Removal leaves personal settings and Codex’s own trust records alone.
When someone added a later Codex group, an empty group stays behind so
the later hook keeps its position. A private receipt identifies that
empty slot for reuse. Otherwise removal deletes the registration receipt.

If another hook moves the guard to a different position, Claude Code
can keep using the unchanged entry. Codex ties trust to its position.
Preview removal, remove the guard, add it again and review `/hooks`.
These commands apply to both available agents.

- A return code of **3** means a step needs attention, often Codex trust.
  One agent can succeed while the other needs work. Read both lines.
- If the checkout moved or an interpreter changed, preview and add again
  from the working installation. Check trust and restart existing sessions.
- After an interrupted add, update or removal, run `guard status`.
  It reads the current settings without changing them. To keep the
  guard, run `guard add` again. To leave it out, run `guard remove`.
  Both commands preserve other hooks saved since the interruption.
- For a linked, read-only or version-controlled file, use a writable
  personal agent home outside version control. Review broken JSON, edited
  entries or unrecognized staged files by hand. Keep any staging folder
  until you have compared the files. Retry the original command after review.
- A line the guard cannot parse passes without a warning. If the guard
  itself fails, the call still passes and the guard tries to leave a
  marker for status without saving the command. Correct the reported
  problem and repeat the add step to check the launcher and clear it.

## Limits

Codex checks mixed-case program names such as `Git` and `GIT`, while
Claude Code’s `Bash(*git*)` filter only selects calls containing lowercase `git`.

Unknown directories, missing repositories, new repositories created by
the command, and temporary checkouts under `TMPDIR`, `/tmp`,
`/var/folders` or `/dev/shm` pass. Reinitializing an existing shared
checkout does not exempt it. Scripts, aliases, hidden or dynamically
constructed Git calls, other tools such as `rm`, and people’s own terminal
commands are outside coverage. This does not control push access, new
databases, claims between writers, policy enforcement, background
services, compiled clients or administrator setup.

**Antigravity remains unverified.** Its [hook format](https://antigravity.google/docs/hooks/)
and [ACP integration](https://antigravity.google/docs/ide/extensions/acp/#hooks)
need a trial inside T3. In a disposable account with a fresh
`--gemini-dir`, first let `run_command` create an example marker. Clear
it. Add a `PreToolUse` hook for `run_command` that records invocation and
returns `{"decision":"deny","reason":"acme-stop"}`. Repeat with the
profile’s `config/hooks.json`, workspace `.agents/hooks.json`, both,
and a separate standalone home. Verify the next model request contains
the refusal, the marker is absent and an unrelated command still runs.
Test missing and linked files, timeout, nonzero exit and removal. Record
versions and the selected profile, then clean up the fixture.
