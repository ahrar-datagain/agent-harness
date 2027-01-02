# Choosing a model

If you name a model or machine, Harness uses it or starts nothing. Otherwise it chooses.

`harness work place` puts evidence before load for `hard_change` (including `review.high_risk_paths`), `audit` and `plan_challenge`. In `roster-facts.toml`, `prefer_proven` favors scores within tolerance of the best over unrated models.

`harness roster advise --kind writer` shows ties. Repeat with `--task TITLE` and optional `--ticket KEY`.

[Distribute](everywhere.md) `~/.config/agent-harness/starts.toml` with `codex`, `claudeAgent` or `antigravity`. Clear with a comment.

```toml
provider = "NAME"
until = 2027-02-01T00:00:00Z

[repos]
"ROOT" = "Acme"
```

List each root from `git rev-list --first-parent --max-parents=0 HEAD`.
