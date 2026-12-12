# Check a repository for private names and keys

Run the following in your **agent-harness** folder on the machine that
runs Git. This puts the command on your current shell's path.

```sh
uv sync --frozen
export PATH="$PWD/.venv/bin:$PATH"
```

Now open your **project** in that same shell and run

```sh
harness leak protect --dry-run
harness leak protect
harness leak status
```

Look for `Protection active.` Check each Git program listed. The preview
tests whether the current Git actually runs hooks from configuration.
If it can't, nothing is installed. Use Git 2.54 or newer. On macOS, run
`brew install git` and make sure your shell selects the new Git. On Linux,
use a current Git package for your distribution. Repeat the three commands.
An editor, agent or desktop app using another Git may still miss the checks.

Protection applies to this local repository and its linked worktrees.
Other contributors must enable it in their own copies. Git reads an extra
configuration file in its common directory. Existing hooks and
`core.hooksPath` stay in place. Moving the project keeps its protection.
After moving agent-harness, put its new command on your path and run
`harness leak protect` in the project again.

The first time you enable protection it trusts that existing tracking
branches belong to the configured remote. If you just changed the
remote address, run `harness leak scan --range HEAD` before enabling
protection to check the branch's entire available history.

## Choose private names

Keep one name per line in `~/.config/agent-harness/leak-denylist.txt`,
or under `$XDG_CONFIG_HOME/agent-harness` if set. Use the same
[local list as skills](adding-a-skill.md#check-for-private-names).
Without it the built-in checks still run. The list is read on each check.
A name split across two lines can go undetected.

The preview shows which lines already occur in committed files at `HEAD`,
and how many files use each. Those terms are allowed here after protection.
This lets you use your own project's name inside the project. Read the
preview first. Run `protect` again to recalculate after changing the list.
An uncommitted edit cannot grant itself that allowance.

## Try it in a disposable repository

After putting `harness` on your path, run this whole block in a shell.
It creates a separate list and project and contacts no remote.
The first commit should stop at line 2 with `denylist:L1`.
The second should pass. The block removes its temporary folder on exit.

```sh
(
  set -eu
  demo=$(mktemp -d)
  trap 'rm -rf "$demo"' EXIT
  export XDG_CONFIG_HOME="$demo/config"
  mkdir -p "$XDG_CONFIG_HOME/agent-harness"
  printf '%s\n' 'Acme & Example' > "$XDG_CONFIG_HOME/agent-harness/leak-denylist.txt"
  git init -q -b main "$demo/project"
  cd "$demo/project"
  git config user.name Example
  git config user.email example@users.noreply.github.com
  harness leak protect --dry-run
  harness leak protect
  harness leak status
  printf 'Notes\nAcme & Example\n' > notes.txt
  git add -- notes.txt
  if git commit -qm example; then
    echo 'Unexpected success. Check which Git you are using.'
    exit 1
  fi
  printf 'Notes\nPublic example\n' > notes.txt
  git add -- notes.txt
  git commit -qm example
  harness leak unprotect
)
```

## Understand a refusal

Read the profile, file, line, column and rule. For a path or a binary,
line zero means the object itself. For readable strings in a binary,
the column is a byte offset starting at one. Sensitive parts of paths
are hidden. The matched value is never printed by the scanner.

- Remove a real key, rotate it and use a secret store. Replace a private
  name with a public example. Stage the correction and retry.
- At push time, fix the commit identified in the report. Adding a clean
  commit on top still sends the earlier one. Coordinate before rewriting
  history that someone else uses.
- For a false alarm, a person can run the exact `harness leak approve ID`
  command printed by the check in an interactive terminal. Inspect the
  file and rule, then type `yes` to allow that rule for that value at that
  path in this repository. A different value or path needs another
  decision. A pipe or a terminal with a known agent marker is refused.
  Open a normal terminal yourself. This prevents accidental approvals
  but cannot verify who is typing. Binary approvals cover the complete file. Run
  `harness leak status` to list approvals and `harness leak revoke ID` to
  withdraw one. Keep the local Git state private.
- A change to your Git identity removes the exemption for your own name
  and email on the private list. Verify the new settings before repeating
  `harness leak protect`. Message text and built-in checks always apply.

The default `product` profile checks keys, credentials, home paths,
private names and sensitive file locations. A colleague's email and an
ordinary private IPv4 or IPv6 default can pass. The profile checks your
own login and home directory, names on your list, and individual tailnet
IPv4 addresses. Local connection defaults and placeholders can pass.
Pictures, icons, fonts, sound
and video need a recognized signature and matching extension. The
scanner checks readable strings including metadata. **A screenshot
showing private data can pass.** PDFs, archives, spreadsheets, databases,
compiled files and other binaries stop for inspection. An unreadable
archive member is covered by the decision on the entire file. A key
or private name the scanner finds inside still gets a separate finding.
If the file itself cannot be read or a Git object is missing, restore
access or fetch the missing history and retry. The harness
repository uses `strict` rules, including email and private IPv4 checks
and its committed `leak-allow-binary` policy.

## Run checks by hand

| Command | What it reads |
| --- | --- |
| `harness leak scan --staged` | Changes in the active Git index |
| `harness leak scan --range HEAD` | All available history reachable from the current revision, including root commits |
| `harness leak scan --range HEAD~1..HEAD` | Commits in a range, including their messages and identities |
| `harness leak scan --message notes.txt` | The supplied message file |
| `harness leak scan --tree` | Tracked files and nonignored untracked files on disk, including old and locally allowed findings |

The check returns 0 on success, 3 for a refusal, 1 if it cannot produce
a report and 2 for incorrect arguments. Git reports a hook veto using
its own exit code.

## What reaches a remote

At `commit-msg` the hook reads the staged content, message and identities.
It respects a partial commit's temporary index. Other hooks may still
change the result. Some Git operations skip this check.

At `pre-push` the hook reads finished outgoing commits, branch and tag
names, annotated tags and metadata. It catches skipped commits even if a
later commit removed the finding. Changes inherited from a merge parent
are checked in the source commits. A value already in the old side of
the same change is allowed. A first push to a known remote uses its
tracking refs to narrow the history only if Git fetches from the same
place it pushes to. An HTTPS and SSH address can name the same place.
A new address triggers a full walk
of the available history. Old tracking tips left over from an address
change are excluded from that shortcut. A shallow repository only has
its local history. Protect submodules separately.

These are local checks against accidents. `--no-verify` can skip them.
Other hooks can still run after a veto. Remote Git LFS contents, other
transfers, server checks, CI sealed lists, pull request text, publishing
and agent tool hooks are outside this protection.

## Repair or remove the check

If the launcher is unavailable, commits warn and pushes stop.
In the original agent-harness folder run `uv run harness onboard`,
then retry. If the folder is gone, restore it first. Run
`harness leak status` in the project to check the configuration,
especially after another tool rewrites it. If Git no longer loads the
include, neither hook can warn you. Run `harness leak protect` to repair it.

To disconnect the checks, run `harness leak unprotect` in the project.
The local records, including approvals, remain for reuse. If the harness
is unavailable, the equivalent Git command in the project is

```sh
git config --local --fixed-value --unset-all include.path harness-leak/hooks.config
```
