# Share commits between machines

In each sender's `~/.config/agent-harness/host.toml`, choose one destination among the existing machines. It must also be able to connect back to each sender over SSH.

```toml
[machines.big]
commits = true

[machines.small]
not_here = ["~/Documents/acme"]
```

On the receiving machine, set `copy = true` under one other machine to give its own unpublished branches a second home. Commits received from others stay at the collection point.

Use `not_here` on the sender with the project's local folder under the machine to exclude. This also restricts onward sharing through the collection point. It leaves existing copies in place. A missing folder excludes nothing. The `checkouts` setting controls where jobs run.

Give work on a detached HEAD a branch before leaving the machine. Tags, stashes, submodule contents and Git LFS files need separate handling.

## After a power failure

If transfers stop with `leak_git_failed there`, check the receiving repository for `packed-refs.lock` in its common Git directory. Remove a stale lock only after confirming no Git process is using the repository.
