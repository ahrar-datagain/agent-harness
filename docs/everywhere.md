# Shared settings

Where rules originate, add a row before the final `[end]` in `~/.config/agent-harness/everywhere.toml`.

```toml
[[row]]
id = "thread-list"
what = "Hours after completion in T3 groups"
file = "~/.config/agent-harness/thread-list.toml"
same = true
```

Put only `completed_hours = 36` in `thread-list.toml` (1–8760 whole hours).
Each machine applies it on its next scan after rule delivery.
Missing or invalid files give 12 hours. Check `harness doctor` and correct the source.

Before deleting a file, let its row disappear everywhere or the file may return.
Unregister hooks first. Keep scripts while conversations can call them or Claude may block every step.

`add` must tolerate retries. Never use it for sign-ins, keys, hooks, T3 servers, system packages or hard-to-undo work.

For JSON `holds` with `add = true`, removing a name undoes additions everywhere.
Pre-existing names stay. Local removals make exceptions.
