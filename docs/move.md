# When a thread changes machines

Before the first move, [name the destination](room.md#allow-a-machine) in the source machine’s `host.toml`.
Use `[machines.NAME]`. For moves alone use `checkouts = []`. Only the owner may set
`move_without_click = true` for that destination.

**Check what will travel.** Passwords in the conversation and secrets in tracked files can go with it.
Stashes stay behind. Commit any work you need from a stash first. Name outside notes with `--notes`.
Put the next step in your last answer. T3 can start the thread immediately on arrival.

## If the move breaks off

1. Run `harness move` on the source machine to locate the thread and resume unfinished moves.
   After a week, or if background checks stop, this needs a manual run.
2. If the person declined the card, run `harness move back MOVE` there to undo preparation.
   Once the thread arrives, start any return trip from its new machine.
3. An incomplete folder prevents another move. Before editing, run `harness move finish MOVE` where
   instructed, using the reported move ID. Check the files and branch at the destination.

Keep the original entry until the comparison succeeds. Save any pictures, older messages
and command output you still need before deleting it. Check timestamps for the last unanswered request.
T3 can put older replies last.

## After a T3 update

A 503 while T3 converts its store can last minutes. Check `curl -s http://127.0.0.1:3773/` on that machine.
Let startup finish without restarting T3. Check whether the turn resumed before sending another message.
