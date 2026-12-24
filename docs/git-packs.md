# Commits that Git loses while several fetch

Git can lose a commit that it has just fetched. It happens when two processes fetch the same commit into one repository
at the same moment, and Git tidies up in between. The harness lets many threads work in one repository, so it can happen
to every project here. One setting of Git prevents it for commits with a name:

```sh
git config --global repack.packKeptObjects true
```

`harness onboard` and `harness doctor --fix` set it, once and only if you haven't set it yourself. They say what they have
written, and in which file. No hook and no other command writes it. `harness doctor` says when it's missing.

## What happens without it

1. The first fetch stores the commit in a file of its own, a pack.
2. Git tidies up after the fetch: it lists the packs that it will merge into a new one.
3. The second fetch brings the same commit. That is the same pack, and Git marks it with `.keep` for a moment.
4. Git now makes the new pack. It leaves out what is marked.
5. Git deletes all packs on its list, also the marked one.

The commit is gone, and no command has said anything. If a branch or another name stands for it, Git refuses later
fetches there: `fatal: bad object …`, `… did not send all necessary objects`.

With the setting, step 4 leaves nothing out. We tried a second fetch at every moment of the tidying up, with Git 2.54.0 and
2.56.1: no commit with a name was lost, also in a partial clone, with `gc.bigPackThreshold`, with
`repack.writeBitmaps`, and with packs that somebody keeps for good. `git gc` by hand is covered too.

**`maintenance.auto=false` prevents only part of it.** Git then no longer tidies up after a fetch, but `git gc` by hand can
still lose a commit, and the packs pile up. You don't need it with the setting above. `gc.auto=0` doesn't stop Git 2.54.0.

**What the setting costs:** a pack that somebody marked with `.keep` for good can be copied once when Git tidies up.

## Fetch with a name

**The setting doesn't cover a commit without a name.** `git fetch ADDRESS main` and `git fetch ADDRESS 1a2b3c…` write only
`FETCH_HEAD`, and that is no name. When Git packs the whole repository anew, such a commit can still be lost. So give it a
name in the same command:

```sh
git fetch ADDRESS +main:refs/heads/from-there
```

If a commit is missing after a fetch without a name, fetch it again, with a name. Nothing else is broken then: Git gives no
name to a commit that isn't there.

## A name whose commit is missing

`harness radar`, `harness doctor --workspace PATH` and the brief at the start of a session name it, with the way out. They
change nothing. A shallow or partial clone lacks commits on purpose, and nothing is said there.

| What has lost its commit | What brings it back |
| --- | --- |
| Names of one remote, such as `refs/remotes/origin/…` | `git fetch origin` |
| Names of several remotes | Take the empty names away: `git update-ref -d NAME COMMIT`. The next `git fetch` of each remote brings them back |
| Anything else, also a branch that is checked out, or the `HEAD` of a worktree | `git fetch ADDRESS +COMMIT:refs/keep/NAME`, from any repository that still has the commit |

Git refuses a fetch as long as any other name is still broken. So bring back all names of one remote in one command, and
take the others away first.

If nobody has the commit any more, only its empty name is left to take away. This loses nothing more:

| What it is | What to run |
| --- | --- |
| A name that is checked out nowhere | `git update-ref -d NAME COMMIT` |
| A branch that is checked out | First `git switch` to another branch in that folder, then the same command. The other way round, the next commit there would begin a new history without the old one |
| The `HEAD` of a worktree | `git switch` to a branch in that folder. If the folder is gone, `git worktree prune` |

## Set on purpose

| What you have set | What the harness does |
| --- | --- |
| `repack.packKeptObjects` in your own Git settings, whatever the value | Leaves it. If it is `false`, `harness doctor` names the file |
| `false` in one repository | Leaves it. `harness doctor --workspace PATH` names the repository |
| `false` for some folders only, with `includeIf` in your settings | Writes nothing, as a line for all could override yours. Set it to true yourself, above that `includeIf` |
| Your settings file or a folder on the way to it is a link, or it can't be written | Writes nothing, and says why. Run the command above, or add the line where you keep the file |
| `maintenance.auto` or `gc.auto` | Never looks at it, never changes it |

To take the setting back: `git config --global --unset repack.packKeptObjects`.

`tests/test_git_packs.py` holds the exact moment with the real Git. When its half without the setting fails, Git has
mended the defect, and this page can go.
