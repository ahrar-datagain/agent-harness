# Who gets the work

## As a lead

Forward to the captain at once. If none is assigned, start a visible `CAPTAIN · Search · results`.
Use `harness desk take-over project` for an approved handover.

## As an agent

If the project lead starts you directly, `WRITER · Search · sorting` matches the captain by subject. If two captains match, name yours with `--to THREAD` in a report. Addressing a question leaves your assignment unchanged.

## An empty account

For a thread holding sign-in details, put its ID in the project's `.harness.toml` on its own machine. It will wait for its provider there.

```toml
[moves]
stay = ["THREAD_ID"]
```
