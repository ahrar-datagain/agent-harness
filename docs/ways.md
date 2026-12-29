# Write a main way

Name each task in `.harness.toml` under `[ways]`. Commit its command and script together. Each version runs its own copy.

```toml
[ways]
build = "make build"
start = "scripts/start-copy"
import = "scripts/import"
edit = "scripts/edit"
export = "scripts/export"
```

Write answers and files to `$OUT` for comparison. Give each command the settings it needs explicitly. Keep live credentials out.

For example, the harness's `lands` way runs [hourly cleanup](parity.md#what-cleaning-up-removes) on two finished checkouts, one with an unsaved file, and records which folders remain.

With `start`, the tasks run in sequence against `$AT` and share `$DATA`. Serve on `$PORT` in the foreground. On SIGTERM, stop anything you started outside the process group within ten seconds. Omit `start` for independent commands. Each gets a separate home and can run alongside the others.

## Both versions to use by hand

Use `harness ways try BASE..TIP` on Linux. To test an upgrade, do the work with `use old`, then open what it saved with `use after`.
