# Scale checks and agent hooks

[Scale Architect](../skills/scale-architect/SKILL.md) also works independently of the [general rules](shared-rules.md),
local reminders and project checks.

## What runs

| Stage | Trigger | Behavior |
| --- | --- | --- |
| Design | UserPromptSubmit | Suggest a workload and a check for a relevant request. |
| Migrations | The same prompt | Say what of [everybody's migrations](migrations.md) concerns this agent, where the repository has any. |
| Implementation | PostToolUse | Inspect the edit payload for potential repeated work and capacity changes. |
| Consistency | The same edit | Identify affected writes, consumers, search and cache scopes to verify. |
| Recovery | SessionStart | Keep the delivery record across compaction and resume. |
| Review | Explicit evidence checker in review mode | Compare measured work and outcomes against the approved policy. |
| Release | Explicit evidence checker in release mode | Require the revision, independently pinned report and source files. |

[The listener](listener.md) checks prompts and successful edits. It uses the migration map and a background reader.
It cannot see all edits, including shell redirects and external changes. Matches can miss indirect risks or flag safe code.
Prompts need both engineering intent and a matching topic. A new edit invalidates the prior acknowledgement.

## The hooks

[Installation](release-check.md#refresh-installed-hooks) covers Claude Code, Codex and existing T3 Antigravity profiles.
Review the [five Codex entries](listener.md#where-a-hook-has-to-be-a-program) and start a new session.
`harness scale status` reports listener coverage. On older setups use `harness scale show` or `harness scale add`
with `--agent claude`, `--agent codex` or `--agent antigravity`. Retry interrupted changes with the same command.
Edited or duplicate groups require inspection.

### T3 Antigravity

The [ACP protocol](https://antigravity.google/docs/hooks/) uses direct commands at SessionStart and PreInvocation.
The PostToolUse matcher covers file writes and edits. Successful edits leave the tool response intact and queue topics
until PreInvocation. Invocation zero also checks the prompt. Standalone profiles stay untouched.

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
The clock speaks after every step, so it has one row for each conversation
and day, which counts how often it spoke and adds up its characters.
When Scale cannot acquire its state lock, it stays quiet and records one
`skipped_busy` event. A skip contributes zero additions and zero characters.
The report estimates one token per four characters. Local telemetry
stores a session digest and text length, omitting the message body.
Output without a native ID is grouped as `unattributed`. A busy or
unavailable telemetry store can leave a gap in these counts.

To remove legacy scale commands, run the following. The listener keeps checking prompts and edits.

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
