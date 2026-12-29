# Protect a repository

## Choose private names

Put one name per line in `~/.config/agent-harness/leak-denylist.txt`.
Use full names for common words. A leading or trailing `*` allows a match inside a word on that side.

In the project, review `harness leak protect --dry-run` before enabling protection.
Names already in tracked files at `HEAD` can become exceptions.
Repeat `harness leak protect` after list changes and check `harness leak status` for each Git you use.
Protect other clones and submodules separately.

## Private workspace checks

In a private workspace, `[leak]` with `private_names = "allow"` in `.harness.toml` permits literal names
in reviews and tickets. Regular expressions, credential checks and installed Git protection still apply.

## If a push stops

Rotate a real key. Fix the outgoing commit that contains it. A later deletion still sends the earlier commit.
Coordinate with anyone using that history before rewriting it.
Inspect screenshots yourself. A scan can miss private text in the picture.

## Repair a damaged check

After moving the harness, put its current command on your path. In the project, rerun
`harness leak protect` and look for `Protection active.` in `harness leak status`.

If the approval record is damaged, stop concurrent checks. Find the common directory with
`git rev-parse --git-common-dir`. Restore `harness-leak/state.json` from a trusted backup for that repository.
Without a backup, run `harness leak unprotect`, move the damaged `harness-leak` folder aside,
review the preview and protect again before committing or pushing. This loses previous approvals.
