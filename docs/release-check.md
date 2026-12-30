# When a release check needs a person

If the approved checker imports a module the candidate removed, run both checks against the same full commit IDs. From the approved version run
`harness release check --source --base BASE --candidate TIP`.
From the candidate run
`uv run harness release check --base BASE --candidate TIP`.
The first independently checks history and exported files. Only the second builds and tries the package.

Run checks on our own machines. Ask the owner before starting the paid GitHub workflow.

## Skills on a machine with an installed release

To recover a replaced skill, find its old and current locations in the placement's `kept` record under `~/.local/state/agent-harness/skills-release`. Check both for edits. An open editor can still write to the old folder. Move the current copy outside every agent's skills folder before putting the saved one back. Keep the records.

## Refresh installed hooks

On the authorized installation machine, after switching the launcher, use `~/.local/bin/harness skills install` as the owner of the provider settings. Keep the temporary build separate. A person approves new Codex entries under `/hooks`. Check delivery in a fresh session.
