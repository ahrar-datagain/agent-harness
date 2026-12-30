# A temporary provider for new work

On the machine that distributes rules, set `~/.config/agent-harness/starts.toml`.
Use the full result of `git rev-list --first-parent --max-parents=0 HEAD` for every repository in the project.
One unlisted repository leaves the usual provider choices in effect.

```toml
provider = "codex"
until = 2027-01-02T00:00:00+05:30

[repos]
"1234567890abcdef1234567890abcdef12345678" = "Acme"
```

Before `[end]` in `everywhere.toml`, add this once.

```toml
[[row]]
id = "starts"
what = "Provider for new work"
file = "~/.config/agent-harness/starts.toml"
same = true
```

To cancel early, distribute a past expiry. Deleting the source leaves copies active.
Check each checkout with `harness roster advise --kind writer --json`.
