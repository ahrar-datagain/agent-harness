# Compaction checkpoints and logical-point advice

Claude Code compacts a conversation when its context reaches a fixed
threshold, often in the middle of a task. `harness compact` makes every
compaction keep and restore working state, and tells the agent when a
finished task or a commit at large context is a good point to compact.

It never ends a turn and never blocks a compaction. It sends nothing anywhere, but
for one question to Colophon after a new ticket: [which number is new](work-tickets.md#what-was-found-harness-work-add).
Claude Code's own auto-compaction stays the safety net.
Scheduling a compaction at a logical point belongs to the host that owns the
conversation (for example a T3 Code client sending a bare `/compact` between
turns), not to this hook.

## What runs

| Event | Behavior |
| --- | --- |
| PostToolUse (`Bash`, `TodoWrite`, `TaskUpdate`, edit tools) | Records a checkpoint. At a verified logical point with context at or above the advice threshold, adds advice for the agent; once per step of further growth. |
| PreCompact | Adds fixed summary instructions (what to keep and drop) and the checkpoint counts. Never blocks. |
| PostCompact | Resets the advice baseline for that native session. |
| SessionStart (`compact`) | Restores the checkpoint, labelled as historical, and asks the agent to re-read the task list and `git status`/`git log -1`. |

A logical point is one of:

- a task moving from pending or in progress to completed, confirmed by
  `TaskUpdate` or by matching a unique, nonempty name across both
  `TodoWrite` lists. Missing or ambiguous transitions give no advice.
- one direct foreground `git commit` whose output has exactly one commit
  summary line. Leading `cd dir &&` and `git add ... &&` steps and a `$(...)`
  message are fine. Nested shell scripts, other chains, `;`, `||`, pipes and
  dry runs (`--dry-run`, `--short`, `--porcelain`) do not count.
- a `git commit` that Git's own log shows. This is for `-q`, where Git prints no
  summary, and for a commit with other steps around it. The commit has to be in
  the log of the folder that the command names, made during this call, and its
  subject has to stand in the command, as a whole line or between quotes. So what
  somebody else commits in a shared folder does not count. Nor does an amend
  without a new message, a message from a file, a dry run, a commit that counted
  already, or what a rebase or cherry-pick replays. This needs Claude Code
  2.1.119 or later, which says how long a call took. After a failed call, such as
  a commit whose push was refused, Claude Code runs another hook and nothing
  counts.

Context size is read from the tail of the session's own transcript, counted
the way T3 Code counts it. The hook never reads across a compaction, and
ignores samples older than the last compaction. When it cannot tell, it
gives no advice.

In a plain terminal the advice also shows to the person as "a good time to
run /compact". Inside T3 Code (`T3CODE_THREAD_ID` set) only the agent sees
it. In a native subagent the advice suggests ending with a short hand-off
report if more of its assignment remains.

## Data it keeps

The checkpoint holds counts and ids only: the kind and time of the last
logical point, the last commit id, the number of file edits since the last
compaction and todo counts. It holds no todo text, commit subjects, commands,
paths or tool output, and hook output holds none either. Files live in the
harness state directory under `compact/sessions/`, named by a hash. Inside
T3 Code the checkpoint follows the T3 thread, so a prepared compaction copy
with a new native session finds it. Advice bookkeeping follows the native
session. A subagent has its own checkpoint and advice counters. Restoring
a checkpoint and resetting its edit count happen under the same lock.

For a commit without a printed summary the hook starts `git reflog` in that
folder, reads at most 20 lines and keeps the id alone.

The hook reads a transcript only when it is the session's own file
(`<session_id>.jsonl`) directly inside a project folder of the installed
Claude home or of `CLAUDE_CONFIG_DIR`, after resolving links. Homes that
link their `projects` folder to a shared one work. It opens the file
without following a final link and reads at most 256 KB.

## Set up

[Each installation](release-check.md#refresh-installed-hooks) sets these hooks for Claude Code. If its settings don't say when it
compacts, the installation also writes `autoCompactWindow` = 700,000 there. A value that is there stays. These commands show the
hooks and change the thresholds:

```sh
"$HOME/.local/bin/harness" compact show
"$HOME/.local/bin/harness" compact add --dry-run
"$HOME/.local/bin/harness" compact add            # advice from 250,000 tokens, then every 75,000
"$HOME/.local/bin/harness" compact add --soft 200000 --step 50000
"$HOME/.local/bin/harness" compact status
"$HOME/.local/bin/harness" compact remove --dry-run
"$HOME/.local/bin/harness" compact remove
```

The thresholds are saved, so `status` and later `add` calls keep them.
`status` prints the configured auto-compact windows it can read (top level,
per model and `CLAUDE_CODE_AUTO_COMPACT_WINDOW`) and warns when Claude would
compact (window minus about 33,000 tokens) at or before the advice point. It
cannot see per-launch flags or provider overrides.

Only Claude Code is supported. Install once into the settings file that all
your Claude homes load. A file named `disabled` in
`<state>/compact/` turns every hook into a no-op. While it exists, `status`
reports disabled and exits 3. Re-registering keeps the switch in place.
If an install or removal is interrupted, preview the original command with
`--dry-run` and retry it. The installer recovers only its own staged write.

`remove` unregisters the hooks and then deletes the session checkpoints
and saved thresholds. Running it in a home with no such installation
keeps shared state intact.

Subagent compaction hooks need Claude Code 2.1.323 or later. Earlier versions
omit `agent_id` there, so a subagent's compaction could touch the main
agent's checkpoint.

## Limits

- Advice is advice. The agent can ignore it, and it cannot trigger a
  compaction itself.
- A prepared T3 compaction copy that is later discarded can still reset the
  shared edit count.
- Task tools are off by default on some models. Without `TodoWrite` or task
  tools, only commits are logical points.
- Codex and Antigravity manage their own compaction and are not covered.
