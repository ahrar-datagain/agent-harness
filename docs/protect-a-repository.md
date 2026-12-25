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
If it can't, nothing is installed. [Get a newer Git](#which-git-it-needs) and
repeat the three commands. An editor, agent or desktop app using another Git
may still miss the checks.

Protection applies to this local repository and its linked worktrees.
Other contributors must enable it in their own copies. Git reads an extra
configuration file in its common directory. Existing hooks and
`core.hooksPath` stay in place. Moving the project keeps its protection.
After moving agent-harness, [repair the check](#repair-or-remove-the-check).

What a remote has already is not looked through again. To check the whole
history of a branch once, run `harness leak scan --range HEAD`.

## Which Git it needs

The harness needs Git 2.54.0 or newer. `harness doctor` checks it. With an
older one most commands still work. One that fails names the version it found
and the one it needs. A release candidate counts as older. These parts came last:

| Since | What uses it |
| --- | --- |
| [2.54](https://github.com/git/git/blob/v2.54.0/Documentation/RelNotes/2.54.0.adoc) | Checks of commits and pushes that are set up in Git's configuration |
| [2.51](https://github.com/git/git/blob/v2.51.0/Documentation/RelNotes/2.51.0.adoc) | `%(objectmode)` of `git cat-file`: which files a proof stands for |
| [2.45](https://github.com/git/git/blob/v2.45.0/Documentation/RelNotes/2.45.0.txt) | Trees in place of commits for `git merge-tree`: what a close compares |

[These commands](../README.md#what-the-machine-needs) bring a newer one. An agent
that finds an older Git updates it itself.

## Choose private names

Keep one name per line in `~/.config/agent-harness/leak-denylist.txt`,
or under `$XDG_CONFIG_HOME/agent-harness` if set. Use the same
[local list as skills](adding-a-skill.md#check-for-private-names).
Without it the built-in checks still run. The list is read on each check.
A name split across two lines can go undetected.

In a product repository, `Ana` matches `ana_id` and `getAnaData` but leaves
`analysis` alone, including when checking which names are already in use.
One star at either end opens that side, so `acme*` also matches
`acmecorp.com` and `*acme*` matches anywhere within a word.
For a common word like Max or Grant, list the full name.

The preview shows which lines already occur in committed files at `HEAD`,
and how many files use each. Those terms are allowed here after protection.
This lets you use your own project's name inside the project. Read the
preview first. Run `protect` again after changing the list.
An uncommitted edit cannot grant itself that allowance.

### Private workspace checks

Workspace checks block names on the local list by default. When a private
workspace is allowed to share those names in reviews, handoffs and tickets,
its maintainer can set this in the workspace's `.harness.toml`.

```toml
[leak]
private_names = "allow"
```

To allow a name in a private workspace, list it as a literal. Regular
expressions (`re:`), secret and credential checks still apply. Set
`private_names = "block"` or remove the key to restore the default.

The setting applies to `land-check`, `land`, `consult`, `work start`,
`submit`, `land`, `done`, `sync`, `handoff` and an explicit `leak scan`
in an unprotected product repository. A landing reads the destination
workspace's policy. Linked checkouts can inherit their original container's
policy. An invalid setting stops the check.

In allow mode, stderr includes `leak private_names=allow allowed_matches=N`,
even with `--json`. The count includes all scanning passes, so a name in a
file and the resulting review brief can count more than once. Installed Git
protection, strict repository scans, CI and release checks are unchanged.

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

Repeated findings for one file, rule and value show the first location
and a count. The check shows up to 20 groups, putting keys and private names
first. Add `--all` to the scan to see every group, for example
`harness leak scan --staged --all`. A blocked push shows the revision
to check. For several pushed branches, check each tip. Only displayed
refusals get approval IDs. If a hook cannot safely show the path to the
command, follow the PATH setup at the top of this page before trying
its suggestions.

- Remove a real key, rotate it and use a secret store. Replace a private
  name with a public example. Stage the correction and retry.
- At push time, fix the commit identified in the report. Adding a clean
  commit on top still sends the earlier one. Coordinate before rewriting
  history that someone else uses.
- For false alarms, review the IDs and run the printed approval command
  in a normal terminal. Keep just the IDs you mean to allow. For example,
  replace `ID1 ID2` in `harness leak approve ID1 ID2` with two IDs.
  Check the file and rule for each one, then type `yes` once for the
  whole batch. A pipe or a terminal with a known agent marker is refused.
  This prevents accidents but cannot verify who is typing. Each approval
  applies to one rule, path and value in this repository. A binary
  approval covers the complete file.
- Run `harness leak status` to list approvals. Remove one or more with
  `harness leak revoke ID1 ID2`. Revocation needs no confirmation.
  Both commands leave everything unchanged if any ID is unknown and
  report that error with exit code 2.
- A change to your Git identity removes the exemption for your own name
  and email on the private list. Verify the new settings before repeating
  `harness leak protect`. Message text and built-in checks always apply.

The default `product` profile stops keys, credentials, private names on
your list, local stores, dumps and unrecognized binaries. It gives notes
for your home and runtime paths, tailnet addresses and host names, and
T3 references.

The commit check mentions each kind once. A push omits these notes.
Manual scans show them under **Notes** and return 0 for notes alone.
To block a login or host name, add it to your private list. A colleague's
email, ordinary private IP defaults and local connection examples can pass.
Pictures, icons, fonts, sound and video need a recognized signature and
matching extension. The scanner checks readable strings including metadata. **A screenshot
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
are checked in the source commits. A merge can also keep what one of its
sides had taken out. No commit shows that as a change, so the check compares
each merge with what both sides go on from. It names the merge if the value is
still there at the end of the push. One more commit that takes it out is
enough. `harness land` does the same. A value that was in the same file before
the change is allowed. In another file it counts as new, also if the file only
got another name: an approval holds for one file.

Of a branch that is there already, the remote has just said how far it goes.
For a new one the check asks the remote itself what it has, once for each push.
That takes one or two seconds, changes nothing in your repository and never
asks for a password. What your last fetch saw is not used, because somebody can
have deleted or replaced a branch there since. It plays no part either whether
you have pushed to this address before. With several push addresses, each is
asked for itself.

If there is no answer, all of the history is looked through. The check says why:

- The remote took longer than 20 seconds. If there was only much to get, run
  `git fetch` and push again.
- Git could not read from it. If it wants a password or a key each time, save
  the sign-in.
- A rule in your Git settings (`insteadOf`) sends every fetch from this address
  somewhere else, for example to a mirror.

A shallow repository only has its local history. Protect submodules separately.

These are local checks against accidents. `--no-verify` can skip them.
Other hooks can still run after a veto. Remote Git LFS contents, other
transfers, server checks, CI sealed lists, pull request text, publishing
and agent tool hooks are outside this protection.

## Repair or remove the check

If the launcher is unavailable, commits warn and pushes stop.
If agent-harness is missing, restore it. In its **current folder**, even
if you moved it, rebuild the command and put it on your path.

```sh
uv sync --frozen --reinstall-package harness-cli && export PATH="$PWD/.venv/bin:$PATH"
```

Return to your **project** in the same terminal. Refresh the hook so it
uses the current command. This also recalculates the private names already
present at `HEAD`.

```sh
harness leak protect
harness leak status
```

Check for `Protection active.` and retry the push.
Use `harness leak status` to check the configuration,
especially after another tool rewrites it. If Git no longer loads the
include, neither hook can warn you. Run `harness leak protect` to repair it.

If the local record is damaged, stop other checks and run `git rev-parse
--git-common-dir` in the project. Its `harness-leak` folder should belong
to you and have mode 0700. Restore `harness-leak/state.json` from a
trusted backup for this repository. Without a backup, disconnect the
checks as described below, move the damaged folder aside, and repeat the
initial setup before committing or pushing. Starting over forgets approvals.
Review the preview again.

To disconnect the checks, run `harness leak unprotect` in the project.
This keeps approvals and configuration for reuse under `harness-leak/`
in the Git common directory and a shared cache of clean files under
`${XDG_STATE_HOME:-$HOME/.local/state}/agent-harness/leak/`.
To erase them after removal, close any active checks, find the common
directory with `git rev-parse --git-common-dir`, delete only its
`harness-leak/` folder and delete `seen.sqlite` and any `seen.sqlite-wal`
and `seen.sqlite-shm` files from that cache directory.
This forgets the project's approvals across worktrees and makes the
next scan rebuild the cache.

If the harness is unavailable, the equivalent Git command to disconnect
the hooks in the project is

```sh
git config --local --fixed-value --unset-all include.path harness-leak/hooks.config
```
