# Project checks between edits

In `~/.config/agent-harness/host.toml` on Linux, use the main checkout's path. Its worktrees inherit the entry.

```toml
[listener.checks."~/work/acme"]
suffixes = [".py"]
quick = ["~/bin/check", "--changed"]
command = ["~/bin/check"]
pause = 90
```

Choose one full check. Use `command` locally, `line` for a program that sends the work elsewhere, or
`tools = ["ruff", "pyright"]`. A remote failure has no local fallback.
`pause` sets the idle time in seconds before a full check.

With `light = true` under `[listener]`, use `quick` alone for local project commands.
Silence from a quick check says nothing about the whole checkout.

Programs receive checkout-relative paths as arguments. Return JSON with completed `tools`, `findings` and any
`unavailable` tools. Each finding needs `path`, one-based `line` and `column`, `rule` and `message`.
Mark a verified new finding in a dependency with `"new": true`.
Exit 0 for clean, 1 for findings, 2 for incomplete.

Only set `equals` to a command if the same checks and baseline apply. A clean reply tells the writer to skip it.
