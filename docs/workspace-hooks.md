# Workspace inbox and guard

For linked assignments, peer updates and lead transfer, see the separate
[team notification and guard profiles](coordination.md#provider-hooks).
An existing inbox registration alone does not enroll a project.

A project can already have an inbox reader and a guard that checks proposed
writes. Starting an agent in a nested Git repository may leave the parent
project's hooks behind. The workspace adapter reuses those two programs
where the host supports their events.

For a mandatory write check, see [Require a current ticket](ticket-guard.md).
The ticket check and the inbox reader can be used independently.

## Check the active setup

Run these commands from the harness checkout. Replace the example paths.
The first command reports the shell's provider when it has an unambiguous
hint. This hint never grants access.

```sh
uv run harness hooks status --workspace /work/app
uv run harness hooks status --workspace /work/app/backend --json
uv run harness doctor
```

With no workspace argument, status checks all approved workspaces.
Exit 3 means no applicable approval or a check needing attention. Codex
is queried once for all roots in a workspace. Its trust count covers the
managed and recognized native handlers as seen from each root. Repeated
user settings count once for each root where they must work.

| Report | What it establishes |
| --- | --- |
| Registered | The expected handler is present in the profile. |
| Enabled and trusted | Codex's own hook listing reports both for the matching command, source, event and matcher. |
| Native | The project already owns a matching direct Python hook. The adapter defers to it. |
| Pending | No callback result has been recorded for this adapter, root and event. |
| Observed | The installed adapter successfully handled an event, including a test replay. |
| Failed | The last callback could not verify or run its approved handler. |

A live delivery needs separate evidence. Put a harmless unique notice in
the intended thread's inbox. Verify its message in the running conversation,
its read receipt and an empty pending queue. Check that a second event
does not repeat it. Do not copy alert text into diagnostics.

## Review and activate

Use two existing Python files you control. The inbox accepts a JSON
`hook_event_name` and uses `T3CODE_THREAD_ID` to read only its own notices.
It writes nothing when empty, or a `hookSpecificOutput` with that
`hookEventName` and string `additionalContext`. The guard receives
`PreToolUse`, `cwd`, `tool_name` and selected path and command fields in
`tool_input`. It returns an empty result to proceed or a
`permissionDecision` of `deny` and a reason. Each program must work under
isolated Python with the standard library. The adapter runs the approved
source with its original `__file__`. It never runs the proposed tool.

```sh
uv run harness hooks add --workspace /work/app \
  --include-root /work/app/backend --include-root /work/app/frontend \
  --inbox /work/app/hooks/inbox.py --guard /work/app/hooks/guard.py
```

The preview takes the interpreter, adapter and library from the same
installed Harness runtime under the user data directory. A launcher into a
checkout virtual environment fails this check. The approved reader and
guard run in separate isolated processes. See [hook counts](scale.md#reminders-and-privacy)
for the text measurements recorded after a response.

Review the code and compare the two digests. Repeat the command with
`--apply-sha256` followed by the plan digest when authorized. A change to
the reviewed code, nested roots, agent profiles or native registrations
requires a new preview. Never approve a command based on its name alone.

The launcher lives in user settings. Outside the selected workspace it
does no project work. Include each nested Git root explicitly. The adapter
recognizes direct isolated Python commands in project `.codex/hooks.json`
and `.claude/settings.local.json`. Check for custom wrappers and other
project sources before installing. Existing direct commands remain under
their provider's control. Changes to them appear at the next status check.

| Provider | Inbox events | Guard |
| --- | --- | --- |
| Claude Code and Codex | SessionStart, UserPromptSubmit, PostToolUse | PreToolUse before recognized file or shell operations |
| Antigravity | SessionStart and PreInvocation before a model call | PreToolUse translated to a deny decision |

The Antigravity handler preserves the preceding tool's output. It does
not need to replace that output to tell the agent about an inbox message.
A provider can ignore a broken or timed-out hook. Retain the application's
own access controls.

## Repair or remove

`uv run harness hooks sync --workspace /work/app` restores missing
registrations for an unchanged approval. `harness onboard` also checks
previously approved registrations. Neither grants new provider trust.
If an installer reorders commands, run sync after that installer settles.
Check Codex's native review for the exact changed entries and run status
again. The T3 chat composer may have no `/hooks` command. Use the native
Codex client with the same home and project. A loaded session may still
hold an older configuration.

```sh
uv run harness hooks remove --workspace /work/app --apply
```

Removal uses saved ownership receipts and leaves other hooks and project
files alone. Configuration lives under the harness config directory's
`inbox/`. The harness state directory's `inbox/` holds runtime copies,
ownership receipts and value-free callback results. No transcript or
notice body belongs in these records. The project still owns its inbox
and its retention policy.

An active T3 conversation can also receive a notice before the next
provider event through the [optional T3 delivery client](../integrations/t3-delivery/README.md).
