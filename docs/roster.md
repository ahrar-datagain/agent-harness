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
Use `hard_change` also for a writer on the paths a project marks as high risk.
Whoever asks names the kind. The harness does not know the paths of the work.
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

## The version in use

A line has one recorded version in use on this machine. Whoever asks for the
line gets that version, by whatever name: the line itself, an alias, the
provider's `default`, or a team launch that copies the launching thread's model.
`roster resolve`, `roster advise` and `harness consult` all ask the same record.
An exact model that somebody wrote down stays as written. Two spellings of one
name are one version, and T3's own spelling is used for the launch.

What is in effect is computed, by one function for everybody: what a person
chose, else what the rule put into use, else, while T3 lists neither, what was in
use before. A version that was sent back is never served by itself. If every
listed version was sent back, every name of the line gives the same refusal, with
the command that allows one again. One that is named by hand still works.

When T3 lists a newer version, it is on trial first. The kinds under `[trial]`
get it. The others keep the version in use.

```sh
harness roster versions
harness roster upgrade
harness roster use INSTANCE/MODEL --by owner --reason "their words"
harness roster back INSTANCE/MODEL --by lead --reason "what went wrong"
harness roster allow INSTANCE/MODEL --by lead --reason "why again"
harness roster pin INSTANCE/MODEL --by owner --reason "why"
harness roster release INSTANCE/LINE --by owner --reason "why"
harness roster rebuild --by lead --reason "what was wrong"
```

- `versions` shows what is in use, since when, by which change, who decided it
  and why, and what is on trial with what it still lacks.
- `upgrade` syncs the record of runs, notices what T3 lists now and takes the
  steps that are due. Run it every few hours. A session start notices and decides
  too, but does not sync. It waits for no other session, and names each version
  on trial once with what is still missing. The lines in the preference order are
  followed, by whatever name they stand there, and those that did work here in
  the last 90 days. A line that is once on record stays followed, and is spoken
  of only while somebody asks for it. The others take the newest listed version,
  as before.
- `use` puts a version into use now. **It stays until a person ends that.** Newer
  ones are tried beside it. One that passes is said to be ready, with the command
  to take it and the command to let the rule decide again.
- `back` leaves a version, in use or on trial, whoever put it there. It names the
  model, never a number. What was in effect before it is in effect again.
- `pin` keeps a line on one version, and nothing newer is tried.
- `release` ends what a person chose. The version in use does not change with it.
- `allow` takes back that a version was sent back. For one that does not work and
  stays all the same, it counts anew from now.

What the owner decided, only `--by owner` changes. Every command that is shown was
checked first: it does something now, and with the `--by` that it names.

If T3 stops listing the version in use, an earlier one stands in. One that was
never in use here is taken only when no earlier one is left. The version comes
back by itself as soon as T3 lists it. While T3's list cannot be read, what does
not need another version still works.

### Where it is kept

Every step is a fact with an identity of its own that never changes. All of them
stand in `model-versions.json`, and the same file lies in two folders: the data
folder and the state folder of the harness. Whoever reads takes the steps of both
together, in an order that depends on the steps alone.

| Lost | What everybody reads | Who has to do something |
| --- | --- | --- |
| one file older, missing or damaged | everything, from the other | nobody. The next writer completes it and keeps a damaged one beside it |
| one folder full or closed | everything. The step counts, and the command says which file lacks it | nobody. The next look completes it |
| both folders full or closed | what it was. The command fails | whoever can make room |
| both missing | nothing, as before the first look | nobody |
| both damaged | no version by itself. One that is named by hand works | a person: `rebuild` |
| each has a decision that the other lacks and that contradicts it | no version by itself for that line | a person: `use`, `back` or `release` |

`rebuild` goes on with every step that can still be read, keeps both files under
another name, and shows which decisions of people are left and which numbers are
gone. A decision that a newer harness recorded and this one does not know pauses
its line too.

Three things cannot be noticed here: both files put back to an older day, as with
the whole home folder, a step that got into one file only, whose folder is lost
before the next look, and a file that somebody wrote by hand to look right. After
restoring a backup, look at `harness roster versions`.

A new version makes three to five steps, about 500 bytes each. Ten lines with a new
version every month make about 500 steps a year.

An older harness on the same machine does not know this record and takes the
newest version. The program is replaced in place at an install, so every new
call follows the record at once. Only a command that runs at that moment is old.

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
- `[trial]` takes `kinds`, the work that gets a new version first, and `hours`,
  how long it is on trial at least, from 1 to 720. The kinds can be any of
  `writer`, `research`, `docs` and `probe`. The costlier ones cannot take part.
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
