# Write a main way

Commit scripts and commands in `.harness.toml`. Each version runs its own copy.

```toml
[ways]
build = "make build"
start = "scripts/start-copy"
edit = "scripts/edit"
```

Give commands explicit settings and no live credentials. Write results to `$OUT`. With `start`, ways share `$DATA` and run in order against `$AT`. Serve on `$PORT` in the foreground. On SIGTERM stop outside processes within ten seconds. Without `start`, ways have separate homes and can run together.

## Browser pictures

For invented data only, add `pictures = ["edit"]` in both versions and the current project. Use fresh contexts on `$AT`, fixed clocks and IDs. Mark changing text with `data-volatile`. At each settled Playwright step name its source files.

```js
const helper = process.env.HARNESS_PICTURE
if (helper) await (await import(helper)).picture(page, "Edit saved", ["src/edit.ts"])
```

## Both versions to use by hand

On Linux run `harness ways try BASE..TIP`. Save with `use old`, then reopen with `use after` to test an upgrade.
