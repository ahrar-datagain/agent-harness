# Settings shared by every machine

Edit `~/.config/agent-harness/everywhere.toml` where the general rules originate.
Keep `[end]` last.

## A row

```toml
[[row]]
id = "shared.starts"
what = "Which agents start on each project"
file = "~/.config/agent-harness/starts.toml"
same = true
```

Before deleting a shared file, remove its `same = true` row and wait for the list to reach every machine.
Otherwise the next update can restore it.

For a hook, remove its registration first. Keep the program until no open conversation can call it.
A missing Python script can block every step in Claude.

An `add` command must tolerate retries. Never use it for sign-ins, keys, hook registrations,
T3 tool servers, system packages or anything hard to undo.

## Names in a list of settings

For a JSON list with `holds` and `add = true`, remove a name from the row to undo it everywhere.
Pre-existing names stay. Removing one locally makes an exception.
