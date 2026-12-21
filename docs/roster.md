# Selecting a model

`harness roster` shows the current T3 instances, model lines and advertised
options. Use `harness roster resolve INSTANCE/LINE --effort high --json` for one
concrete target. Use `default` for the provider's uniquely flagged default.
Above the highest shared effort the resolver lowers the request and warns.
Provider-specific modes require an exact advertised value.

T3 refresh behavior varies by driver. Catalog age over 24 hours produces a
warning. An explicit `--max-age-hours N` enforces a positive whole-hour limit.
To refresh manually, open **Settings → Providers → Refresh provider status**
in T3. Resolution reads the current user's local snapshots only. T3 checks
the actual project and availability again at launch. A workspace without T3
needs exact reviewer pins in its [review policy](workspace-policy.md).

## Advice for the selecting agent

`harness roster advise --kind writer --json` returns the first eligible line
in the declared order, each alternative and the reasons for exclusion.
The order is a dated working preference from the lead. It carries no owner
mandate. Use the actual work scope with `harness consult` to establish review
or evaluation independence. Advice alone cannot establish independence.
It never dispatches, switches a model, starts a trial or records a choice.

The other supported kinds are `hard_change`, `review`, `evaluate`,
`plan_challenge`, `audit`, `research`, `design`, `docs` and `probe`.
Tight and unknown states preserve the configured order. Exhausted lines and
unresolved selectors are ineligible. A stale standing fact or a prior
measured with a different version or effort is labelled for review and
does not reorder candidates. Keep the decision details in the agent workflow.

Advice reads the last completed local sync once. Run `harness roster sync`
separately to populate or finish the store. Evidence is shown by provider
instance and resolved line. It never changes the order. Stops cover all
runs over 14 days. Switches use only runs with a known switch status.
Verification and model-attributed verdicts cover the requested kind over
90 days, each with its own observed sample size. A missing sample appears
as unavailable (`null` in JSON). A measured zero appears as `0/n`.

## Local settings

Optional overrides live in `roster-facts.toml` in the user's harness config
directory, normally `~/.config/agent-harness/`. Start with the packaged
[working order](../packages/harness-core/src/harness_core/roster-facts.toml).
A new invocation reads both files. Removing an override restores its default.
Keep the local file private and use plain TOML dates in UTC.

- Each `[thresholds]` key overrides the bundled value individually.
  `tight_percent` must be below `exhausted_percent`. Both are positive
  percentages through 100. `pace_factor` and `max_usage_age_minutes` are positive.
  The pace calculation compares the reported share used with the share of the
  window elapsed at its check. Missing or expired readings become unknown.
  Without a reliable clock, a positive tight or exhausted signal still applies.
  A scoped window affects only the matching models.
- `[billing]` maps each instance ID to `subscription_weekly`,
  `api_per_token` or `unknown`. No plan is inferred from a price or benchmark.
- Each `[[preferences]]` table replaces the order for its `kinds` with
  `lines` in `INSTANCE/LINE` form, an `effort`, `observed_at` and `review_by`.
  Give each kind only one table per file.
- Each `[[facts]]` entry needs an `id`, a `provider` instance, an optional
  `line`, a `kind` (`plan_rule`, `quota_multiplier`, `operational_caveat`,
  `deprecation` or `retirement`), a short `summary`, a public HTTPS
  `source_url`, `observed_at` and `review_by`. Use a source without credentials
  or a query string. Avoid private names and account details.
- Each `[[priors]]` entry uses the same ID, instance, source and dates,
  a required `line`, the task `kind`, `metric`, numeric `score`,
  `tested_version`, `tested_effort` and `tested_harness`. A historical
  version is evidence only. Never copy it into a floating selector.

Local facts and priors replace matching IDs within their own section.
If the file is malformed or unreadable, `harness roster` warns once and
shows the plain T3 inventory. Direct `resolve` never reads the file.
The `advise` command returns `roster_config_invalid` until the file is fixed.
