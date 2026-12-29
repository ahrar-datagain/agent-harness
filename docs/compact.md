# After a conversation is compacted

## After compaction in T3

Claude Code and Codex get the thread title, thread ID, environment ID and lead at the next step.
[The listener](listener.md) lists files by checkout in this order.

1. **Uncommitted files first.** If this is the only open thread bound to a T3 worktree, Git supplies
   the open files in each repository there. This includes new files, staged changes and shell writes.
2. **Files this thread committed.** Each checkout's own HEAD log names its direct commits since the
   thread began. A rebase or cherry-pick does not add the files it brought in. A file still open
   appears only in the first list.
3. **Edits elsewhere.** In a shared checkout or outside the worktree only completed edits recorded
   by T3 for this thread count. These include both paths of a move. Shell writes can be missing,
   and T3 may have deleted older edit records.
   Claims and another writer's changes cannot add a path to this list.

If Git doesn't answer for a checkout, the list says which `git` command has what is missing. What T3 or the harness could not find out
otherwise stands only in the answer of `harness compact files`.

`*` means Git sees uncommitted changes at that path now. In a shared checkout another writer
may have changed the same file since. Check the diff before committing. `?` means status unknown.

As space allows, the listener names up to 60 open files in the thread's own worktree and 20 other
paths in all. It gives the number left in each list. Run `harness compact files` in the same thread
for all of them.

After that [nothing counts as told any more](listener.md#nothing-is-said-twice): the brief comes whole, and every state once again.

Both providers send `SessionStart` with source `compact`. Codex 0.180
[queues that event](https://github.com/openai/codex/blob/rust-v0.180.0/codex-rs/core/src/session/mod.rs#L5541-L5545)
when it installs the compacted history and [runs it before continuing](https://github.com/openai/codex/blob/rust-v0.180.0/codex-rs/core/src/session/turn.rs#L875-L903).
Ordinary steps do no extra bookkeeping. The existing listener registration covers this event.

## Claude Code checkpoints and advice

Claude Code compacts a conversation when its context reaches a fixed
threshold, often in the middle of a task. `harness compact` makes every
summary keep the working state, and outside T3 tells the agent when a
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
| After each step, asked of [the listener](listener.md) | Records the last commit or finished task. At a verified logical point with context at or above the advice threshold, adds advice for the agent, once per step of further growth. Not in T3. |
| PreCompact | Adds fixed summary instructions (what to keep and drop, and word for word the lines that the next steps need) and the checkpoint counts. Never blocks. |
| PostCompact | Resets the advice baseline for that native session. |
| SessionStart (`compact`) | Counts edits from zero again. It says nothing to the agent. |

A logical point is one of:

- a task that `TaskUpdate` has set to completed.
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
  already, or what a rebase or cherry-pick replays. How far back it
  looks goes by the last step of the same agent.

Context size is read from the tail of the session's own transcript, counted
the way T3 Code counts it. The hook never reads across a compaction, and
ignores samples older than the last compaction. When it cannot tell, it
gives no advice.

In a plain terminal the advice also shows to the person as "a good time to
run /compact". Inside T3 Code (`T3CODE_THREAD_ID` set) there is none: T3 sums
up by itself. In a native subagent the advice suggests ending with a short hand-off
report if more of its assignment remains.

## Data it keeps

The checkpoint holds the kind and time of the last logical point and the last
commit id. It holds no commit subjects, commands, paths or tool output.
The list of files above is read on demand. Checkpoints live in the
harness state directory under `compact/sessions/`, named by a hash. Inside
T3 Code the checkpoint follows the T3 thread, so a prepared compaction copy
with a new native session finds it. Advice bookkeeping follows the native
session. A subagent has its own checkpoint and advice counters.

For a commit without a printed summary the hook starts `git reflog` in that
folder, reads at most 20 lines and keeps the id alone.

The hook reads a transcript only when it is the session's own file
(`<session_id>.jsonl`) directly inside a project folder of the installed
Claude home or of `CLAUDE_CONFIG_DIR`, after resolving links. Homes that
link their `projects` folder to a shared one work. It opens the file
without following a final link and reads at most 256 KB.

## Set up

[Each installation](release-check.md#refresh-installed-hooks) has Claude Code ask [the listener](listener.md) at these moments. If its settings don't say when it
compacts, the installation also writes `autoCompactWindow` = 500,000 there. A value that is there stays. These commands show
and change the thresholds:

```sh
"$HOME/.local/bin/harness" compact show
"$HOME/.local/bin/harness" compact add --dry-run
"$HOME/.local/bin/harness" compact add            # advice from 200,000 tokens, then every 50,000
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

These advice settings apply only to Claude Code. Install once into the settings file that all
your Claude homes load. A file named `disabled` in
`<state>/compact/` disables the advice and checkpoint hooks. While it exists, `status`
reports disabled and exits 3. Re-registering keeps the switch in place.
If an install or removal is interrupted, preview the original command with
`--dry-run` and retry it. The installer recovers only its own staged write.

`remove` unregisters legacy commands and deletes their checkpoints and saved thresholds.
Where the listener has replaced those commands, it keeps running and retains this state.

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
- Codex gets the thread and file list only. Antigravity has no compaction hook here.
