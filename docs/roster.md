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
It never dispatches, switches a model or starts a trial.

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

It works wherever T3 is. Each installation and each night read the runs of T3 in, and a session start looks at what T3
lists now.

Nothing says which version is in use. **It is worked out each time**, from what T3 lists,
what a look has found out about each version, and what people said. The first of these
that T3 lists is what everybody gets:

1. what a person chose, also if it failed here or was left before,
2. the newest version that has passed here and has not failed,
3. the first of those that nobody has tried here, in the order in which they were seen. Of
   those that one look saw first, the ones that are older than the version in use come
   first, then the others. Of each the newest comes first, and last what T3 calls old,
4. the newest one that failed, because something has to answer.

What a person left is none of the last three. If a person left every version that T3
lists, every name of the line gives the same refusal, and the way out is `use` or `allow`.

Whoever asks for the line gets that version, by whatever name: the line itself, an alias
or the provider's `default`.
`roster resolve`, `roster advise` and `harness consult` all get the same one. An exact
model that somebody wrote down stays as written. Two spellings of one name are one
version, and T3's own spelling is used for the launch. A name that T3 gives to a line and
to one version in it stands for the line, and the commands that need a version refuse it.

A newer version than that one, which has neither passed nor failed, is on trial. The kinds
under `[trial]` get the newest of them. The others keep the version in use. If the one on
trial does not offer the effort that the work asks for, the version in use does that work
too, and the answer says why.

If T3's list cannot be read, the last one that could be read counts. No new version is
noticed then, and doctor and `harness brief` say so. What is known goes on being
judged, and a trial goes on.

```sh
harness roster versions
harness roster upgrade
harness roster use INSTANCE/MODEL --by owner --reason "their words"
harness roster back INSTANCE/MODEL --by lead --reason "what went wrong"
harness roster allow INSTANCE/MODEL --by lead --reason "why again"
harness roster pin INSTANCE/MODEL --by owner --reason "why"
harness roster release INSTANCE/LINE --by owner --reason "why"
harness roster noted MARK
```

- `versions` shows for each line what is in use and why, what is on trial with what it
  still lacks, what failed, and what people decided, with their reasons.
- `upgrade` syncs the record of runs, looks, and says what it found. Run it every few
  hours. The hourly look looks too, but does not sync, and it waits for nobody.
- `use` puts a version into use now. **It stays until a person ends that**, also while T3
  does not list it: then another one answers until it is back. Newer ones are tried beside
  it. One that passes is said, with the command to take it and the command to let the rule
  decide again. `use` chooses and changes nothing else. If the version had failed or was
  left, that stays on record, and the command says so.
- `back` leaves a version, in use or on trial, whoever put it there. It names the model,
  never a number. If it was what a person chose, that choice ends with it, and the rule
  decides again.
- `pin` keeps a line on one version. While T3 lists that one, nothing newer is tried.
- `release` ends what a person chose for a line, as if nobody had chosen it. The rule
  decides again at once, with what the runs have shown meanwhile, so a newer version that
  has passed is in use right away. The command says which it is.
- `allow` takes a version back in that was left or has failed. It begins anew in every
  respect: a new trial with a day of its own, the last place among the untried, and what
  it did badly before does not count. Only `allow` forgives.

Whoever decides something looks at that line first, so nobody lands on a version that has
failed since the last look. If our runs cannot be asked, the decision counts all the same,
and the command says so.

What the owner decided, only `--by owner` changes. `--by` is the word of whoever runs
the command. The thread that ran it is recorded beside it and shown by `versions`. **That
is a record and no proof.** Every command that is shown was checked first: it does
something now, with the `--by` that it names. A session that may not write shows none.

The lines that are followed are those in the preference order, by whatever name they stand
there, those with any run of ours, and those that a person said something about. A line
with a word or a fact on record stays followed for good. The others give the newest version
that T3 lists, as before.

### How you hear of a change

No agent hears it at its start. Whoever leads the harness gets one line for each version that passed its trial
or failed. It says what was found, then what is in use now, and then the commands that
work. `versions`, doctor and `harness brief` show the same line. It
stays until a person decides anything about that model line, for at most seven days. Only
the outcome is said: a version that passed and then failed is one line.

What is wrong is said for as long as it lasts:

- a version that failed and is used all the same, unless the person who chose it knew.
  **They knew of a failure exactly if the runs up to their word already fail by
  themselves.** So a failure in runs from after the word alone is always said. One run from
  after it is enough if those up to the word do not fail without it. Once such runs are
  corrected, and those up to the word do fail by themselves, it is no longer said. One
  exception: a failure from before the word that was found only after it is said too, until
  one of its runs is corrected,
- a choice that T3 does not list,
- a line with every version left.

`noted` takes a line away and changes nothing else. The line shows the command with a mark
of its own, so an old command takes no newer line away. What lasts comes back after a week.
That every version of a line was left cannot be taken away, because every launch on that
line is refused until somebody has settled it. A time in the future takes no line away.

If no sync has read everything for more than a day, the desk of whoever leads the harness says that no version
is judged, and what settles it.

### What a look finds out

A look asks T3's lists and our own runs about every version of the lines that are
followed, and writes down two facts about each, **that it passed and that it failed**, each
with the runs that show it. They are two facts: a version that fails keeps what it passed
by, and taking one back never touches the other.

**A version passes** when all of this holds:

1. The hours under `[trial]` have passed since its first sight here, 24 by default. That
   is the earliest moment, not a deadline. The next look after it finds it, and every
   message about a trial says when that is.
2. A run on it finished since then.

Whether its work was good is no part of that. Whoever sees that it isn't leaves the version with `back`.

**Or it was at work here before the record of its line began.** That is asked once, by
the first look that finds a version in use, of each version that is not newer than that
one. What a person chose narrows nothing: what counts is the one that the line would
give without that word, or if everything else was left, the one that they chose. One
finished run is enough. So several versions can pass at once there, and the newest of
them is used, even if it has one run here and an older one a hundred. That is what the
line gave before too. After that look nobody passes in this way any more, whatever
happens to the other versions. If the run that showed it is corrected, another one from
before that look can take its place.

**A version fails** when it plainly does not work here, and that means one thing:

- It does not start: two threads failed, and a run of another model of the same
  provider began and finished between those two. Threads that start in the same
  minute fail together when the provider's program is down. A run counts as a
  failed start only if T3 itself holds its failure, that is no limit, filter or
  connection, and T3 shows no answer and no work of a model. That T3 shows nothing
  at all is not the same. T3 can delete old steps by itself, those of a subagent after
  two days. So only the first reading after the end of a run can find that nobody
  answered, and only within two days of that end. What it costs: failed starts from
  before that count for nothing on a new machine, on one that did not sync for longer,
  and after a loss of the record of runs.

Every version is judged, also one that a person chose, that T3 does not list or that has
passed. What it did badly counts for its whole life, also from before its first sight
here, until a person takes it back in.

**A fact falls when one of its runs is corrected**, that is when T3 shows the run otherwise
than before and it is no longer what it was taken for. A run that is only too old to be kept says nothing, so its fact stays. Runs
are kept for 180 days, or 50,000 of them. A version that did not start twice and does now
stays failed until a person takes it back in, because those two runs did fail.

A run is evidence for a version only if it was asked for exactly that version,
and T3 lists who answered and names nobody else. Names are compared as T3 gives
them. One addition is known: Antigravity puts the effort of the run at the end. If T3
lists a model that is called so itself, nobody can tell which of the two answered. That
is settled when the run is read in and kept with it, so what T3 lists later changes
nothing. While T3's list cannot be read, it stays open. Every other run counts for nothing
and stops nothing: one that another model had a part in, one that was asked for by another
name, one that T3 shows otherwise than it was recorded, or one with a time in the future.

Limits, network failures and content filters are none of these. Whether a version
is better or worse at the work decides nothing here. The order of lines is a person's and
is not touched. Going back changes only what is picked next: threads that run on the
version go on with it, and a review that was assigned to it still counts.

Nothing is judged while the last sync failed, is more than a day old, lies in the
future or has pages left to read. `versions` and `upgrade` say which it is, with its way
out, and a person can decide at any time.

A person's word that comes while nothing can be judged counts as it is. No version passes by
it. If the runs are only old, it can still find that one failed.

The day is measured by the clock of this machine. If that is wrong by most of a day while
a line is looked at, a trial can be too short. A finished run is needed all the same.

### Where it is kept

The record is `model-versions/versions.sqlite3` in the data folder of the harness. It has
one row for each version, with the two facts, and the list of what people said, which is
only added to. SQLite refuses a value that nobody could mean, and whoever reads the record
checks every value once more.

A look is one transaction. Everything is read again inside it, so two sessions that look at
once find the same. Our runs are another record. They are read in before that and are never
locked.

A session that may only read, or that starts while another one writes, says what is due.
The next session that can write finds the same and writes it.

**If the record cannot be read**, each line gives the newest version that T3 lists, as
before there was a record. Nothing is written and nothing new is tried. A version that the
owner left can be served then, so `harness brief`, doctor, `roster`, `resolve`
and `advise` say so, with what helps. If it cannot be opened, look at the
disk and at the rights of its folder. If it is damaged, move the folder away to begin anew.

**There is no copy.** What our runs show comes back by itself with the next look. What is
lost with the file is what people decided, and each trial that was running: a version that
has finished a run counts as one that was at work here before. Nobody is told: a record
that was lost looks the same as one that is new.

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
