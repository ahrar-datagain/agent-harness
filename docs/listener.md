# Listener

Linux worktrees inherit the main checkout's entry in `~/.config/agent-harness/host.toml`.

```toml
[listener.checks."~/work/acme"]
suffixes = [".py"]
quick = ["~/bin/check", "--changed"]
command = ["~/bin/check"]
pause = 90
```

After `pause` idle seconds run one full check via local `command`, remote `line` (no fallback) or
`tools = ["ruff", "pyright"]`. With `light = true` under `[listener]`, only `quick` runs locally.
A quick pass is partial. Set `equals` only for matching checks and baseline to skip a clean rerun.

Programs take checkout-relative paths. Return JSON listing completed `tools`, `unavailable` tools and
`findings` with `path`, one-based `line` and `column`, `rule`, `message` and `"new": true` for verified new
dependency findings. Exit 0 clean, 1 findings, 2 incomplete.

## Public resets

Only the grant host polls reset-tracker.com, at most every five minutes. Peers read its offer.
A report can prompt one usage check and grants no room. See `public_reset` in
`harness roster --json`. Heavy use before the next reading can leave a reset marked "announced".
