# Provider mapping and local preview

Use a trusted copy on the agent host. Python 3.11+ on Linux or macOS.
Check the installed release and profile. T3 can run two accounts of the
same provider with different settings, including separate Antigravity
profile directories. A desktop path may not exist on a remote server.

| Behavior | Claude Code | Codex | Antigravity ACP |
| --- | --- | --- | --- |
| Context on session start | SessionStart | SessionStart | SessionStart with an injected system message |
| Context on every user prompt | UserPromptSubmit | UserPromptSubmit | No direct equivalent. PreInvocation runs per model call. |
| Reminder after file edits | PostToolUse on edit tools | PostToolUse on patch application | A post-tool handler can replace the result. To preserve it, queue a reminder for PreInvocation. |
| Conditional, stateful or action-taking behavior | Inspect the implementation and port the actual decision. | Check payload and supported return fields. | Recheck timing and capability. Never assume a native equivalent. |

The editor tools cover different sets of operations. A post-tool reminder
is a cue to check the outcome. It cannot certify success. Shell edits and
other tools can bypass these matchers. In particular, work involving
permissions, destructive behavior or sending data requires separate
review. Keep existing controls in force.

## Generate a preview

From the skill folder, prepare one [example-shaped request](../example.json).
Replace the command with a placeholder **after** identifying its behavior.
The helper ignores command contents. Send only the single relevant group.
Choose `fixed_reminder` only when a constant, reviewed line of text is the
whole effect. The text will be visible in the proposed command. Never
include secrets, data from untrusted input or arbitrary instructions.
Other behavior values return a manual review outcome.

```sh
python3 -I -B scripts/adapt.py preview --target codex --target antigravity < references/example.json
```

The result contains candidate fragments only. Check the source's actual
timeout in seconds, matcher and settings scope. An event containing
multiple handlers needs individual review, including execution order.
Use exact native shapes. Reject a missing timeout or a filter the helper
cannot faithfully preserve.

- **Claude Code and Codex** use a top-level `hooks` object containing
  event arrays. Each entry holds a `hooks` list. For full edit coverage
  the helper accepts the explicit Claude matcher `^(Edit|MultiEdit|Write)$`
  and Codex matcher `^apply_patch$`. The provider receives only context.
- **Antigravity** uses a named top-level definition. SessionStart and
  PreInvocation contain direct command entries. PostToolUse uses a matcher
  and nested commands. The matcher for edits is `^(write_file|edit_file)$`.
  Do not overwrite another definition with the same name.
- For a source edit reminder, the default preview skips an incompatible
  Antigravity target. After the user accepts delayed and coalesced delivery,
  rerun with `--allow-deferred`. The resulting pair preserves tool output
  and sends one message before the next model call in the same conversation.
  A cancelled edit reporting an error queues nothing. If no further model
  call occurs, the reminder cannot be delivered. A zero-byte pending marker
  under the private state directory uses a digest of name, text and
  conversation. It clears on consumption. Never rely on this for a gate.

Exit 0 means every requested draft was produced. Exit 2 means invalid
input. Exit 3 means at least one target needs design, even if another
target has a valid draft. Paths in drafts point to the helper's current
location. Keep it stable and review new versions before enabling changes.

## Check the actual contracts

For one synthetic SessionStart, expect one exact message. Submit an
unrelated event and expect an empty object. For an edit, test a match,
a non-edit, two sessions and rapid edits. With deferred delivery the
post-tool response stays empty, the next model call receives one
reminder, and another call stays quiet. Compare repeated runs in private
fixtures before considering a real profile.

Use the current [Claude Code reference](https://code.claude.com/docs/en/hooks),
[Codex reference](https://learn.chatgpt.com/docs/hooks) and [Antigravity
reference](https://antigravity.google/docs/hooks/). Respect user trust and
profile selection for every provider. Do not copy trust across accounts.
For a real implementation of scoped edit reminders, see the installed
Scale Architect hooks if available. A shared skill needs no command hook
when ordinary guidance is sufficient.
