# When Git cannot find a commit

Give a fetch a fresh destination ref in the same command. `FETCH_HEAD` alone cannot protect a commit during a concurrent repack.

```sh
git fetch ADDRESS main:refs/keep/from-there
```

If another repository still has the missing commits, fetch them together. Give each its own name. Even a failed fetch may bring some back.

```sh
git -C FOLDER fetch --refetch ADDRESS COMMIT:refs/keep/NAME
```

## If no copy survives

Reconnect any missing worktree volumes first. Stop writers. In each affected checkout, keep the working files, including ignored and untracked files. Save the staged versions separately before rebuilding the index. Replace `KEEP` with the absolute path of a new private directory outside the checkout.

```sh
git -C FOLDER diff-files --name-only -z |
  git -C FOLDER checkout-index -z --stdin --prefix=KEEP/
```

Verify the copies. If Git reports an unreadable or unmerged entry, stop and preserve the index and any conflict stages before proceeding.

For a checked-out branch, find its most recent surviving commit in the reflog. Verify that revision with `git show`. If it is `@{1}`, run the following in the affected checkout.

```sh
git update-ref HEAD '@{1}'
git read-tree --reset HEAD
```

This leaves the working files in place and clears staging. Compare them with the saved copies before staging again.

For a branch checked out nowhere, update only its own ref to a verified surviving revision. For a missing remote-tracking commit, try `git fetch --refetch origin` first.
