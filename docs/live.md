# What a release command must do

Add a key to `[live]` in `.harness.toml` only after the installed version understands it. An unknown key can stop the upgrade.

`on` names the release machine. `limit` defaults to `"30m"`. List paths in `aside` only if they need neither review nor a release on their own. Use `read = "landed"` only when the branch already requires approval.

Setting `line` also enables [hourly cleanup on Linux](parity.md#what-cleaning-up-removes) two days after a T3 checkout's last thread closes, provided the checkout is idle and its work is saved.

- `check` runs in the main checkout. Build from `$COMMIT` in a separate directory to check the proposed merge before landing. `quick` gets an export.
- `put` deploys `$COMMIT`. Exit 75 from `check` or `put` means nothing went out and a retry is safe.
- `seen` prints the running commit, or one `NAME COMMIT` per destination. Use `NAME away: reason` for an offline destination.
- `look` prints one problem per line and exits 1 on failure. Use `NAME: STEP action` for work only a person can do.
- `back` restores `$LIVE`, the previous version. In both `put` and `back`, an empty `$PLACE` means all destinations. Otherwise change only the named destination.

## If the harness launcher fails

Use Python 3.12 or newer on the affected machine. Replace `1a2b3c4d` with the previous release's first eight commit digits.

```sh
cd ~/.local/share/agent-harness
ls -d runtime-before-*
old=1a2b3c4d
python3.15 -I runtime-before-"$old"/*/lib/python3*/site-packages/harness_core/version_there.py back "$old"
```

## Our Colophon installation

Compare and save any server edits before running `colophon-live go`. It can overwrite them. Rolling back restores programs and settings. Applied migrations and published npm versions remain. Check that the previous version can still read and write the data.
