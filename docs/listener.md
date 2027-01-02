# Listener

In Linux `~/.config/agent-harness/host.toml`, name the main checkout. Worktrees inherit it.

```toml
[listener.checks."~/work/acme"]
suffixes = [".py"]
quick = ["~/bin/check", "--changed"]
command = ["~/bin/check"]
pause = 90
```

After `pause` idle seconds run one full check via local `command`, remote `line` (no fallback) or
`tools = ["ruff", "pyright"]`. With `light = true` under `[listener]`, only `quick` runs locally.
It gives no full verdict. Set `equals` only for the same checks and baseline. A clean reply skips that command.

Programs take checkout-relative paths. Return JSON listing completed `tools`, `unavailable` tools and
`findings` with `path`, one-based `line` and `column`, `rule`, `message` and `"new": true` for verified new
dependency findings. Exit 0 clean, 1 findings, 2 incomplete.

## Public resets

Only the usage grant host polls reset-tracker.com at most every five minutes. Peers read its offer.
A report can prompt one usage check. It grants no room. `harness roster --json` shows
`public_reset`. Only lower use in an early new window confirms a report.
