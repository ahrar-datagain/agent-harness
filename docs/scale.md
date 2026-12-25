# Scale checks and agent hooks

[Scale Architect](../skills/scale-architect/SKILL.md) works on its own.
[Shared instructions](shared-rules.md), local agent reminders and required
project checks are separate choices. Installing the skills registers no
hooks and grants no infrastructure permissions.

## What runs

In Claude the first four of these start no program: [the listener](listener.md) answers them after the prompt and after the step.

| Stage | Trigger | Behavior |
| --- | --- | --- |
| Design | UserPromptSubmit | Suggest a workload and a check for a relevant request. |
| Migrations | The same prompt | Say what of [everybody's migrations](migrations.md) concerns this agent, where the repository has any. |
| Implementation | PostToolUse | Inspect the edit payload for potential repeated work and capacity changes. |
| Consistency | The same edit | Identify affected writes, consumers, search and cache scopes to verify. |
| Recovery | SessionStart | Keep the delivery record across compaction and resume. |
| Review | Explicit evidence checker in review mode | Compare measured work and outcomes against the approved policy. |
| Release | Explicit evidence checker in release mode | Require the revision, independently pinned report and source files. |

The first five are local reminders from three synchronous hooks. They supply
context and never approve, deny or run a tool. They do not execute project
code or read what is in project files. The one for migrations reads the map
that the harness keeps, and which migrations are newer than that. If the map is
old, it starts one reader in the background. The reminders cannot see every
edit. For example, shell redirects, externally generated code and changes on
another machine need separate review. Token matches can miss indirect effects and can also flag
safe changes. A prompt needs engineering intent as well as a matching
topic. A generic review request stays quiet. Each topic can add guidance
once per native session across prompts and successful edits. A new edit
still invalidates the previous acknowledgement ticket.

## The hooks

[Each installation](release-check.md#refresh-installed-hooks) sets them for every agent that has a settings directory here.
These commands show them and set them again:

```sh
"$HOME/.local/bin/harness" scale show
"$HOME/.local/bin/harness" scale status
"$HOME/.local/bin/harness" scale add
```

They run the harness interpreter in isolated mode with site packages disabled.
Keep the installed wheel environment in place. The stable launcher selects the interpreter and module directory.

Use `--agent claude`, `--agent codex` or `--agent antigravity` to select a
provider. The default covers the existing homes and T3 Antigravity profiles.
Claude Code uses `CLAUDE_CONFIG_DIR` or `~/.claude` and
`settings.json`. Codex uses `CODEX_HOME` or `~/.codex` and `hooks.json`.
The installer appends one group per event and keeps a private ownership
receipt for each. If interrupted, inspect the reported status and rerun
the same action. It refuses to overwrite an edited group. Each group is
committed separately. An interrupted update can leave some groups present.

[Claude Code](https://code.claude.com/docs/en/hooks) must load the user
settings with hooks enabled. [Codex](https://learn.chatgpt.com/docs/hooks)
requires user trust. In the intended Codex home, inspect the three
`agent-harness-scale-v1` entries under `/hooks`. Review their exact command
and path before trusting each. Start a fresh session. Setup never changes
trust. A status query asks the Codex app server about this directory, which
may create its normal startup files. Registration alone cannot prove the
current session ran the commands. Other providers can follow the shared
rule and run the offline tools directly.

If another installer reorders an unchanged reminder, `harness scale add`
can update its local ownership receipt without rewriting the group or any
other command. A new position may require a new review in Codex. A changed
group, missing proof of ownership or duplicate marker needs inspection.

### T3 Antigravity

The [ACP client](https://antigravity.google/docs/ide/extensions/acp/)
uses named groups in `config/hooks.json` inside each existing T3 provider
profile. The installer leaves standalone homes untouched. It registers
SessionStart, PostToolUse for file writes and edits, and PreInvocation.
The [Antigravity hook protocol](https://antigravity.google/docs/hooks/)
uses a separate payload format. A successful edit queues review topics.
The client expects command objects directly for SessionStart and
PreInvocation. Only PostToolUse uses a matcher and nested commands.
If an older installation reports a missing command, preview with
`harness scale add --agent antigravity --dry-run` and rerun without
`--dry-run` to upgrade the owned entries. Start a fresh session.
The post-edit response always leaves the tool result alone. PreInvocation
delivers new topics once, or checks the request at invocation zero.
SessionStart leaves queued topics for PreInvocation. Check the shared rule and
pending topics explicitly after recovery. See the active client's hooks
view when available. Status verifies the registered definitions only.

## Reminders and privacy

The private `scale/pending` directory holds pending topics, a random ticket
and an optional delivery flag in a JSON file. Pending topics suppress
repeat reminders until acknowledgement transfers them to the `.seen` file
alongside earlier prompt and deferred deliveries. The key uses a
digest of the event's native session ID, falling back to a provider
environment ID. With neither, the hook stays quiet. Two native sessions
sharing one T3 thread have separate delivery records. A conversation
covering multiple repositories shares reminders.

From the same agent environment run `harness scale pending`. It returns 3
if reminders need review. After reviewing them, use `harness scale
acknowledge TICKET` with the current ticket. This clears just the reminder
list. Delivery history survives acknowledgement. The CLI checks the
provider IDs visible in its environment and legacy marker-specific slots,
including the T3 thread slot. An ID available only in the event payload
can be invisible to the CLI. A ticket must match exactly one slot and
still be current under lock. Acknowledgement never certifies evidence.
For registration commands, exit 3 means
unavailable, incomplete or unverified. Read all provider results.

`harness stats` shows the most recent session with hook activity in the
workspace. `harness stats --json` lists each retained session and hook
under `hook_text`. Use `--all` to include other workspaces. One addition
is one hook response with text, including any associated system message.
When Scale cannot acquire its state lock, it stays quiet and records one
`skipped_busy` event. A skip contributes zero additions and zero characters.
The report estimates one token per four characters. Local telemetry
stores a session digest and text length, omitting the message body.
Output without a native ID is grouped as `unattributed`. A busy or
unavailable telemetry store can leave a gap in these counts.

To remove only the managed entries run

```sh
"$HOME/.local/bin/harness" scale remove --dry-run
"$HOME/.local/bin/harness" scale remove
```

Existing neighboring commands are preserved. A Codex group may be left
empty so later trust positions do not move. Removal leaves the reminder
state and the skill intact.

## Require evidence where the project needs it

Use the [verification procedure](../skills/scale-architect/references/verification.md)
and [worked example](../skills/scale-architect/references/example/policy.json).
Run source inspection on a changed file and its baseline. Investigate
reported differences. Never use a keyword match alone as a release veto.

For a required stage, select a trusted policy outside the submitted change
and run the evidence checker inside the existing review or release job.
The job must obtain the candidate revision and approved hashes independently.
Run the checker with a time limit and propagate the exit status. A failed
result blocks the gate, an incomplete result holds the claim, and missing
or invalid inputs require correction. Keep any existing checks for raw
plan evidence, application behavior and tenant isolation. The agent hooks
do not modify CI, intercept Git pushes or certify deployment.

### GitHub Actions

The [composite action](../.github/actions/scale-check/action.yml) runs the
same checker with the runner's Python 3.11 or newer. It does not collect
measurements, fetch artifacts or require a service account. In an existing
bounded Linux or macOS job, pin a trusted harness repository to its reviewed
full commit. Replace the illustrative action reference and use inputs from
your own trusted build and evidence jobs. Protect the workflow definition
as well as the pins. Keep the report and policy in regular local files.

```yaml
- name: Check scale before release
  uses: owner/repository/.github/actions/scale-check@REVIEWED_FULL_COMMIT
  with:
    stage: release
    revision: ${{ needs.build.outputs.revision }}
    policy: inputs/scale-policy.json
    policy_sha256: ${{ vars.APPROVED_SCALE_POLICY }}
    report: inputs/observed.json
    report_sha256: ${{ needs.measure.outputs.digest }}
    sources: inputs/evidence
```

For review, set `stage: review` and omit `report_sha256`. The source
directory is optional then. The [harness CI example](../.github/workflows/ci.yml)
uses synthetic data to exercise the action locally. Its example pins can
never establish that a project meets its capacity target.
