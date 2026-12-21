# Scale checks and agent hooks

[Scale Architect](../skills/scale-architect/SKILL.md) works on its own.
[Shared instructions](shared-rules.md), local agent reminders and required
project checks are separate choices. Installing the skills registers no
hooks and grants no infrastructure permissions.

## What runs

| Stage | Trigger | Behavior |
| --- | --- | --- |
| Design | UserPromptSubmit | Suggest a workload and a check for a relevant request. |
| Implementation | PostToolUse | Inspect the edit payload for potential repeated work and capacity changes. |
| Consistency | The same edit | Identify affected writes, consumers, search and cache scopes to verify. |
| Recovery | SessionStart | Return outstanding topics for the same session, including after compaction. |
| Review | Explicit evidence checker in review mode | Compare measured work and outcomes against the approved policy. |
| Release | Explicit evidence checker in release mode | Require the revision, independently pinned report and source files. |

The first four are local reminders from three synchronous hooks. They supply
context and never approve, deny or run a tool. They do not execute project
code or read project files. They cannot see every edit. For example, shell
redirects, externally generated code and changes on another machine need
separate review. Token matches can miss indirect effects and can also flag
safe changes. No repeated reminder for an already pending topic is needed.
A new edit still invalidates the previous acknowledgement ticket.

## Set up the optional reminders

Use the [installed runtime](release-check.md#refresh-installed-hooks). Open each agent once to create its settings directory.

```sh
"$HOME/.local/bin/harness" scale show
"$HOME/.local/bin/harness" scale add --dry-run
```

Read the commands and approve the destinations before installation. They
run the harness interpreter in isolated mode with site packages disabled.
Keep the installed wheel environment in place. The stable launcher selects the interpreter and module directory.

```sh
"$HOME/.local/bin/harness" scale add
"$HOME/.local/bin/harness" scale status
```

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
SessionStart recovers outstanding reminders. The adapter assumes no
additional startup event during compaction. Check the shared rule and
pending topics explicitly after recovery. See the active client's hooks
view when available. Status verifies the registered definitions only.

## Reminders and privacy

For a relevant edit, the runtime saves only topic names, a random
ticket and an optional pending delivery flag under the private harness
state directory in `scale/pending`.
It keys them by a digest of the T3 thread ID or a provider session ID.
No prompt, patch, source text or project name is saved. A conversation
covering multiple repositories shares reminders. A separate conversation
or host needs an explicit handoff. If only the host's event payload has
the ID, the shell command may have no matching session.

From the same agent environment run `harness scale pending`. It returns 3
if reminders need review. After reviewing them, use `harness scale
acknowledge TICKET` with the current ticket. This clears just the reminder
list. It never certifies evidence. A missing session or changed ticket
cannot clear a newer finding. For registration commands, exit 3 means
unavailable, incomplete or unverified. Read all provider results.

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
