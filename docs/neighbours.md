# Who works where

## Several machines

Use the same machine names in each [host file](room.md#allow-a-machine). Connect as the user running T3.
The machines exchange thread titles, paths, branch names and who contacted whom.
An empty `checkouts` list restricts jobs but still allows this exchange.

On the receiver, set `take = false` under `[places]` in `host.toml` to decline other machines’ agents.
A positive `reader_slots` still admits independent readers. Set it to zero to decline those too.

## Files that travel

A remote helper cannot see your uncommitted edits. With `auto` the task can arrive without a named file.
Check the placement notice before relying on the copy. To keep a folder local, set this on the sender.
Listed patterns are exceptions.

```toml
[places.shut]
"~/work/private" = ["notes/**/*.md"]
```

## A commit from another machine `--get`

For a missing tip use `harness radar who --commit MACHINE:BRANCH --get`.
For uncommitted work ask for `MACHINE:refs/harness/open/NAME` and read the snapshot message for omissions.
A submodule needs its own commit.

## Files that everybody touches

In `.harness.toml`, `[neighbours]` with `ignore = ["registry.md#Generated"]` silences overlap notices
for that heading. Omitting `#Generated` hides the whole file.
