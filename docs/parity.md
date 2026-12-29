# Which branch counts

Set the comparison branch in the workspace's `.harness.toml`. Refresh the cached references before relying on them for cleanup.

```toml
[parity]
line = "origin/main"
regenerable_dirs = []

[parity.repos]
api = "origin/qa"
```

## What cleaning up removes

`regenerable_dirs` replaces the defaults. An empty list protects all ignored directories from removal as caches. Add a directory name only if everything ignored under it can be rebuilt in every checkout.

With `[live].line`, the Linux disk check runs hourly. A T3 checkout stays until all its threads have been closed for two days. A claim, an active process, busy Git, a missing branch, unsaved work or an uncertain check keeps it. Ignored files count too, except for disposable caches and installed packages.

If the only extra file is `.lane/PIECE.md`, the harness saves it under `refs/harness/open/FOLDER` using the checkout's folder name and waits for a later pass to verify the bytes and [transfer receipt](commits.md).

The branch goes with the checkout only when the cached main line contains its tip. Otherwise a confirmed transfer lets the folder go and the branch stays so T3 can reopen it. Stashes stay. Each removal is recorded in `disk/worktrees.jsonl` with its date, path, branch, commit and allocated bytes.

## Onto the line

`[live].line` chooses where approved work lands. Use `main` for a local branch or `origin/main` to merge the matching GitHub pull request.
