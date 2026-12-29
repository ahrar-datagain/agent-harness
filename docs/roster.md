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

## A temporary provider for new work

On the machine that distributes the rules, put the owner's choice in
`~/.config/agent-harness/starts.toml`. Replace the example ID with the result of
`git rev-list --first-parent --max-parents=0 HEAD` in the repository.

```toml
provider = "codex"
until = 2027-01-02T00:00:00+05:30

[repos]
"1234567890abcdef1234567890abcdef12345678" = "Shop"
"234567890abcdef1234567890abcdef123456789" = "Orders"
```

List every repository the preference covers. A project containing an unlisted
repository keeps its usual choices. Names are for display only. An empty name shows
the ID. For a single repository, `repo = "…"` and optional `project = "Shop"`
at the top level can replace the whole `[repos]` table.
Use `codex`, `claudeAgent` or `antigravity` and an unquoted TOML date and time
with its offset. Here the last day is 1 January in India. At 18:30 UTC on
1 January the ordinary choices resume, even offline. Each start reads the file.
An invalid file warns in `roster advise` and the launch hook and leaves the ordinary choice in effect.

To distribute it, add this row once before `[end]` in [everywhere.toml](everywhere.md#a-row).

```toml
[[row]]
id = "starts"
what = "Provider for new work"
file = "~/.config/agent-harness/starts.toml"
same = true
```

[Rules distribution](shared-rules.md#to-the-other-machines) sends replacements and retries offline machines.
To cancel early, distribute a past end time. Deleting the source alone leaves copies in use.
Check `harness roster advise --kind writer --json` in each checkout.

- On `t3_thread_launch`, `delegate_task` and `create_threads`, the hook uses the destination's
  eligible writer lines and effort. A provider named by an agent alone can change.
  The hook reports a change of provider or model. It keeps a requested model and effort
  when the preferred provider can run them.
  To preserve a person's explicit choice or a task restriction, supply the target and put
  `Provider reason: the user requested this model` on its own line in the order, or give
  the reason in the title as in [Claude because …](desk.md). A ticket's explicit `--model` also wins.
- A fixed destination stays fixed. Automatic placement checks machine load and availability
  before preferring a provider. If that provider is unavailable, the call's own eligible
  target comes before the caller's default.
  New work returns to the preferred provider when its machine reports room again.
- For reviews use [the independent reader](readings.md) or `harness consult` with the actual
  scope. The preference applies after exclusions. The hook keeps manual review and second-opinion
  targets because the launch alone cannot establish who wrote the piece.
- Existing threads, follow-ups and rechecks stay on their existing provider.
  T3's own interface, provider-native helpers, and any launch without a timely
  [hook](listener.md) response are outside this choice.

## Advice for the selecting agent

`harness roster advise --kind writer --json` returns the first eligible line
in the declared order, each alternative and the reasons for exclusion.
The temporary choice comes first among confirmed eligible lines. With no current readings,
the dated order still gives advice. For `review` and `evaluate`, the order stays unchanged
because the authors are unknown. Use the actual work scope with `harness consult` to establish review
or evaluation independence. Advice alone cannot establish independence.
It never dispatches or switches a model.

The other supported kinds are `hard_change`, `review`, `evaluate`,
`plan_challenge`, `audit`, `research`, `design`, `docs` and `probe`.
Use `hard_change` also for a writer on the paths a project marks as high risk.
Whoever asks names the kind. The harness does not know the paths of the work.
Tight and unknown states preserve the configured order. Exhausted lines and
unresolved selectors are ineligible. A stale standing fact or a prior
measured with a different version or effort is labelled for review and
does not reorder candidates. Keep the decision details in the agent workflow.

Advice reads the last completed local sync once. Run `harness roster sync`
separately to populate or finish the store. Evidence is shown by provider
instance and resolved line: how often it stopped in the last 14 days, and why.
It never changes the order. Switches use only runs with a known switch status.
A missing sample appears as unavailable (`null` in JSON). A measured zero
appears as `0/n`. How a finished piece was judged stands with its reading, and
nobody records it by hand.

## The version in use

A family name follows the newest eligible version in the local T3 catalog.
The same applies to its aliases and to the family named by the provider's
`default`. A version chosen by a person takes precedence while T3 lists it.
`roster resolve`, `roster advise` and `harness consult` use the same choice.
An exact model written in a review policy stays as written.

```sh
harness roster versions
harness roster use INSTANCE/MODEL --by owner --reason "their words"
harness roster pin INSTANCE/MODEL --by owner --reason "why"
harness roster release INSTANCE/LINE --by owner --reason "why"
harness roster back INSTANCE/MODEL --by lead --reason "what went wrong"
harness roster allow INSTANCE/MODEL --by lead --reason "why again"
```

- `versions` shows what each line gives now and what people chose or left.
- `use` and `pin` select one version until somebody changes or releases the
  choice. A pin is marked in the roster. If the version disappears from T3,
  the newest eligible one answers until it returns.
- `release` returns the line to the newest eligible version.
- `back` excludes a version and ends a choice of that version. It refuses
  to leave the line without a model. If T3 later lists only excluded versions,
  the line refuses to resolve until somebody uses `use`, `pin` or `allow`.
- `allow` ends an exclusion. Choosing an excluded version with `use` or `pin`
  overrides the exclusion until release.

Only `--by owner` changes an owner's decision. The command records who ran
it, their thread and reason. The caller supplies the role. Where the name of
a line also names one of several versions, a command that needs a version
refuses that name.

Decisions are local to this machine. The file `model-versions/versions.sqlite3`
in the harness data folder keeps them and the versions listed at the time of a
decision. If T3's list cannot be read, commands that record a decision can
use the saved list and warn. If the record itself cannot be read, the roster
warns and uses T3's list alone, which can include versions somebody excluded.
Check the disk and permissions before moving the folder aside to start over.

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
