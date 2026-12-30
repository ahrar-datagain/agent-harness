# Who can read a note

## Who gets what

Only the owner or lead may change `project_readers` under `[memory]` in the project's `.harness.toml`. A linked worktree uses its main checkout's policy. This setting controls which callers receive project notes through the harness.

Machine-wide notes reach every project. A disconnected machine can still show a retired note until it next receives updates. Check `harness memory status` on the machine that keeps the notes to see who has caught up.
