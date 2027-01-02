# Who can read a note

`project_readers` under `[memory]` in `.harness.toml` names who receives project notes. Only the owner or lead changes it. Linked worktrees use the main checkout's policy.

A shell with a sign from `actor.py` counts as an agent's. Agents other than Claude, Codex and Antigravity need `any`.

Machine-wide notes reach every project. A disconnected machine shows retired notes until its next update. On the keeping machine, `harness memory status` shows who caught up.
