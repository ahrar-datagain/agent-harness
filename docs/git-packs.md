# Commits that Git loses while several fetch

Git can lose a commit that it has just fetched. It happens when two processes fetch the same commit into one repository
at the same moment, and Git tidies up in between. The harness lets many threads work in one repository, so it can happen
to every project here. One setting of Git prevents it for commits with a name, and each installation of the harness makes it
in your own Git settings:

```sh
git config --global repack.packKeptObjects true
```

If you don't want it, set it to `false`: then it stays so, and nobody asks again. If your Git settings are a link, for example into
a repository of your own, or if they can't be written, the installation leaves them alone and says so. `harness doctor` and `harness onboard` say
whether it's set.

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

**Git's task `loose-objects` is no way around it.** `git maintenance run --task=loose-objects` also packs what somebody has
only staged. We tried it: a later `git repack -a -d` then deleted the staged file, because no commit has it yet. So the
harness packs no files of a repository in which people work, only [the names below `refs/shared`](commits.md#what-goes-away-again).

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

`harness radar`, `harness doctor --workspace PATH` and the brief at the start of a session name it. They change nothing.

**If any repository still has the commit**, such as the remote or a clone on another machine, fetch it from there with a
name. This works for every name, also for a branch that is checked out:

```sh
git -C FOLDER fetch --refetch ADDRESS +COMMIT:refs/keep/NAME
```

Fetch all missing commits in one command, with one `+COMMIT:refs/keep/NAME` for each. As long as one is still missing, Git
refuses the fetch, but it keeps what it has brought. `--refetch` brings the whole history, also what Git believes to be
here. If only names such as `refs/remotes/origin/…` are broken, `git -C FOLDER fetch --refetch origin` brings back all that
the remote still has.

**If nobody has the commit any more**, its files are still in the folder where it was checked out. So put the name back to
its last commit that is still there, and leave the files alone.

First keep what is staged there, as the staging area starts anew. This writes the staged version of each file that differs
from the one in the folder. `KEEP` is the full path of a new folder somewhere else:

```sh
git -C FOLDER diff-files --name-only -z | git -C FOLDER checkout-index -z --stdin --prefix=KEEP/
```

If `KEEP` isn't there afterwards, nothing differed. `unable to read` names a staged version that was lost with the commit.
`is unmerged` names a conflict, and the file in the folder stays as it is. Then:

| What has lost its commit | What to run |
| --- | --- |
| What is checked out in a folder: a branch, or `HEAD` itself | `git -C FOLDER update-ref HEAD @{1}`, then `git -C FOLDER read-tree --reset HEAD` |
| A branch that is checked out nowhere, or whose folder is gone | `git -C FOLDER update-ref refs/heads/BRANCH refs/heads/BRANCH@{1}` |
| The `HEAD` of a worktree whose folder is gone | `git -C FOLDER worktree remove GONE` |
| A tag, or a name that its remote has dropped | `git -C FOLDER update-ref -d REF` |
| The stash (`refs/stash`). The older ones stay | `git -C FOLDER reflog delete --updateref --rewrite stash@{0}` |
| The `HEAD` of a bare repository | `git -C FOLDER symbolic-ref HEAD refs/heads/BRANCH` |

If a folder is only away, such as on a disk that isn't mounted, bring it back first. Then the first row is the right one.

After the first row, what the lost commit had brought is there as ordinary changes, together with everything that wasn't
committed yet. Nothing is staged, and you can commit it again. `@{1}` is where the branch stood before. If that is missing
too, take `@{2}` and so on, or a commit of the remote, such as `origin/main`.

A merge, a cherry-pick or a rebase that had stopped can go on. Git no longer lists its conflicts. They are the files that
the first step named as `is unmerged`, and `git -C FOLDER diff --check` finds the marks that are left in them.

`tests/test_git_packs.py` holds the exact moment with the real Git, and runs every command on this page. When its half
without the setting fails, Git has mended the defect, and this page can go.
