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

**This is off until the lead switches it on**, with these lines in the machine's
`host.toml`:

```toml
[model_versions]
on = true
```

Until then nothing below holds. A line gives the newest version that T3 lists. Nothing
is recorded or tried, no session start and no doctor speaks of it, and each of the
commands says that it is switched off. The runs are read in all the same.

A line has one recorded version in use on this machine. Whoever asks for the
line gets that version, by whatever name: the line itself, an alias, the
provider's `default`, or a team launch that copies the launching thread's model.
`roster resolve`, `roster advise` and `harness consult` all ask the same record.
An exact model that somebody wrote down stays as written. Two spellings of one
name are one version, and T3's own spelling is used for the launch.

What is in effect is computed, by one function for everybody: the last decision
about the line that T3 lists and nobody sent back. A decision is the version it began
with, one that the rule put into use, or one that a person chose. If none is left,
another version stands in. That is no decision, and it does not count as one later
either, unless it passes a trial of its own. A version that was sent back is never
served by itself. If every listed version was sent back, every name of the line gives
the same refusal, with the command that allows one again. One that is named by hand
still works.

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
harness roster noted MARK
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
  model, never a number. The decision before it is in effect again. What had been
  decided for the version that was left is over for good.
- `pin` keeps a line on one version, and nothing newer is tried.
- `release` gives what people chose for a line back to the rule. The version in use
  does not change with it. The rule treats it like any other from then on.
- `allow` takes back that a version was sent back. It gets a new trial with a day of
  its own, and is not in use by that. For one that does not work and stays all the
  same, it counts anew from now.

What the owner decided, only `--by owner` changes. Every command that is shown was
checked first: it does something now, and with the `--by` that it names.

If T3 stops listing the version in use, the decision before it is in effect, and the
version comes back by itself as soon as T3 lists it. Only when T3 lists none that was
decided on, one that never was stands in. It stays while T3 lists it, so a still newer
one that appears changes nothing. It is on trial meanwhile. While T3's list cannot be
read, what does not need another version still works.

### How you hear of a change

Nothing is sent. Every session start has one line for each version that the rule put
into use, sent back or found ready beside a person's choice, and for each one that
came into use because T3 dropped another or offered it again. It says in the past tense
what happened and why, then what is in use now, and then the commands that work. The
session is asked to tell its user. What is in use now comes from the same function that
everybody asks, so it is right also before a session has recorded what T3 dropped a
minute ago. `versions` and doctor show the same line, and doctor shows it beside
anything that is wrong with the record.

It stays until a person decides anything about that model line, for at most seven days.
Only the outcome is said: a version that was put into use and sent back before anybody
answered is one line. One that waits for a person has a line of its own, and only while
it can be used. If a clean mark is taken back, the line goes, and it comes back as a new
one when the version is ready again. While nobody can ask the runs, the line says so and
offers no switch.

`noted` takes a line away and changes nothing else. Every change has a mark of its own,
and the line shows the command with it. So an old command takes no newer line away. If
that note is lost, the line comes back for the rest of its days.

If no sync has read everything for more than a day, the session start says that no
version is judged and what settles it. A single page of a longer sync does not count. A
version that does not work and stays is named until it is settled.

### How a line begins

Before the first complete sync of our own runs everything answers as before there
was a record: the newest listed version. Which command runs first after an install
does not matter. The first look that can judge takes the newest listed version
that finished a run here before this harness was first in use, else the newest
listed one. So a version that appears a minute before the install gets a trial.
On a new machine nothing has worked yet. The version that the first look finds stays,
and one that appears later gets a trial beside it.

### What decides

A run is evidence for a version only if it was asked for exactly that version,
and T3 lists who answered and names nobody else. Names are compared as T3 gives
them. One addition is known: Antigravity puts the effort of the run at the end. If T3
lists a model that is called so itself, nobody can tell which of the two answered. That
is settled when the run is read in and kept with it, so what T3 lists later changes
nothing. While T3's list cannot be read, it stays open. Every other run counts for nothing and stops nothing: one that another model had a part
in, one that was asked for by another name, one that T3 shows otherwise than it
was recorded, or one with a time in the future.

A judgment counts while the attempt, the names that answered and the judgment
itself are what they were when somebody gave it. A clean mark also belongs to the kind
of work: if somebody records another kind, the hand-in is named as unmarked again. `roster handback` and `roster
outcome` each keep that for themselves, so a new judgment of one kind never makes
an old one of the other kind count again.

A version on trial goes into use when all of this holds:

1. The hours under `[trial]` have passed since it was first seen here, 24 by
   default. That is the earliest moment, not a promise.
2. A run on it finished.
3. One hand-in of written code was marked clean, with `roster handback`. Hand-ins
   without a mark are named, with the command. A missing mark is unknown, never
   clean, and the version stays on trial.

A version goes back when it plainly does not work here:

- It broke the same rule of ours in two threads. The lead records this with
  `roster outcome ... --cause model --broke RULE`.
- It does not start: two threads failed, and a run of another model of the same
  provider began and finished between those two. Threads that start in the same
  minute fail together when the provider's program is down. A run counts as a
  failed start only if T3 itself holds its failure, that is no limit, filter or
  connection, and T3 shows no answer and no work of a model. That T3 shows nothing
  at all is not the same.

What it did badly counts for its whole life, also from before a loss of the
record, until a person allows it again. If such a judgment was wrong, correct it with
`roster outcome` and allow the version. What it did well counts since its first
sight here. Runs are kept for 180 days, or 50,000 of them, and so are these marks.

The rule goes back only to an earlier decision that is known to work here: T3 lists
it, a run on it has finished that it alone answered, and nothing speaks against it.
That holds for the version the line began with and for what a person once chose too.
If there is none, the version stays. So does everything that a person chose and has not
given back, wherever it stands in the order of decisions. Then `roster advise`,
`roster versions` and every session start say so, with the commands that work, until
somebody has settled it or it works again. One that only stands in is not sent back
either while there is nothing else. It is named in the same way.

Whether a version that waits for a person still meets every condition is asked of the
runs each time. If a clean mark is taken back, it is no longer said to be ready, and it
is said anew when it is.

Limits, network failures and content filters are none of these. Whether a version
is better or worse at the work is shown by its counts and decides nothing here.
The order of lines is a person's and is not touched.

Nothing is recorded while the last sync failed, is more than a day old, lies in the
future or has pages left to read, and nothing about a line whose list in T3 is old
or cannot be used. `versions` and `upgrade` say which it is, with its way out, and a
person can decide at any time. Everything is read once more under the lock before a
step is written, and the step names the list and the runs that it rests on.

A session that may only read the state, or that starts while another one writes
to it, says what is due. The next session that can write takes the step.

Going back changes only what is picked next. Threads that run on the version go
on with it, and a review that was assigned to it still counts when it is done.

The day is measured by the clock of this machine. If that jumps forward by most of
a day between the first sight and the decision, the day is too short. A finished
run and a clean hand-in are needed all the same.

### Where it is kept

The record is one history, one step in each line of `model-versions.jsonl`. Every
step carries a checksum over its own words and the checksum before it. So a file
proves itself up to the first line that is wrong. The same history lies in two
folders, the data folder and the state folder of the harness, and both are written
under one lock. **Two files are never joined.** If one is the beginning of the other,
the longer one is the record.

| The two files | What everybody reads | Who has to do something |
| --- | --- | --- |
| both whole, one of them older | the longer one | nobody. The next look completes the other |
| one missing or damaged | the whole one. It is said what is wrong, how many changes the whole one has, and that a later one that stood only in the other is gone | nobody. The next look writes it anew and keeps a damaged one beside it |
| one cannot be opened | the other one, only for what is in use. Nothing is recorded, also no decision of a person, and nothing on trial is given out | whoever can open the folder. Then the two are compared before anything else |
| both go on after the same beginning, each in its own way | every line in which they do not differ, as ever. A line in which they differ gives no version by itself. Nothing is recorded about any line | a person: `rebuild` |
| a damaged one says something that the whole one does not have | the same | a person: `rebuild` |
| none whole | no version by itself. One that is named by hand works | a person: `rebuild` |
| both missing | nothing, as before the first look | nobody |
| only one could be written | the longer one. The step counts, and the command says which file lacks it and does not end well | nobody. The next look completes it |
| none could be written | what it was. The command fails | whoever can make room |

`rebuild` asks nothing. It goes on with what the files prove: their common beginning,
or the longer one if the other is its beginning. Both are kept under another name. A
version that is sent back at the end of either file stays sent back, with whoever did
it. Every other decision of a person after the common beginning is named with its
command, to be decided again. What can be read after a wrong line proves nothing. It
stops its line, says what it reads, and waits for a person. Then all is recorded again.

A decision that a newer harness recorded and this one does not know pauses its line too.

Three things cannot be noticed here: both files put back to an older day, as with the
whole home folder. A step that got into one file only, if that file is lost, put back or
cut off exactly at the end of a line before the next look. The command had not said that
it was done. And a file that somebody made by hand to look right. After restoring a
backup, look at `harness roster versions`.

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
