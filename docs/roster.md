# The model for new work

`harness work place` prints its choice as `modelSelection`. Without it T3 uses the caller's provider.
For `hard_change`, `plan_challenge` and `audit` the roster order counts before machine load.
Files under `review.high_risk_paths` are `hard_change`.

## A temporary provider for new work

Where rules originate, write `~/.config/agent-harness/starts.toml` and [distribute it](everywhere.md).
`provider` is `claudeAgent`, `codex` or `antigravity`.

```toml
provider = "NAME"
until = 2027-02-01T00:00:00Z

[repos]
"ROOT" = "Acme"
```

Take `ROOT` from `git rev-list --first-parent --max-parents=0 HEAD` and list every repository of the project.
For no preference leave only a comment in the file. Deleting it leaves copies active.
