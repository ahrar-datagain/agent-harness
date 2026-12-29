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

The list replaces the defaults. An empty list protects all ignored files during worktree cleanup. Add a directory name only if everything ignored under that name can be rebuilt in every checkout.

## Onto the line

`[live].line` chooses where approved work lands. Use `main` for a local branch or `origin/main` to merge the matching GitHub pull request.
