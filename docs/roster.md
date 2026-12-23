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

Everybody gets what the last step about the line wrote. If T3 does not list that version
now, another one stands in until it is back: **the newest older one that has worked here
and was not sent back**, else the one that was seen here first. That is worked out for
whoever asks and is never written, so it is no decision and there is nothing to undo.

A version that was sent back is served to nobody, by no name, also not by its own. If
every listed version was sent back, every name of the line gives the same refusal. The
way out is `use`, or `allow`. A name that T3 gives to a line and to one version in it
stands for the line. The commands that need a version refuse it.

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
harness roster restore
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
  model, never a number. Then the newest older one that has worked here is in use, and
  not what somebody had chosen before it. The command says which. `use` names another.
- `pin` keeps a line on one version, and nothing newer is tried.
- `release` gives what people chose for a line back to the rule. The version in use
  does not change with it. The rule treats it like any other from then on.
- `allow` takes back that a version was sent back. It gets a new trial with a day of
  its own, and is not in use by that. The version in use counts anew from now.

What the owner decided, only `--by owner` changes. `--by` is the word of whoever runs
the command. The thread that ran it is recorded beside it and shown by `versions`. **That
is a record and no proof.** Every command that is shown was checked first: it does
something now, with the `--by` that it names. A session that may not write shows none.

A choice of a person stays while T3 does not list it, and it holds again as soon as T3
does. While T3's list cannot be read, what does not need another version still works.
That T3 lists nothing of a line and that its list cannot be read are two things, and
they are said as two.

### How you hear of a change

Nothing is sent. Every session start has one line for each version that the rule put
into use, sent back or found ready beside a person's choice. It says in the past tense
what happened and why, then what is in use now, and then the commands that work. The
session is asked to tell its user. `versions` and doctor show the same line, and doctor
shows it beside anything that is wrong.

It stays until a person decides anything about that model line, for at most seven days.
Only the outcome is said: a version that was put into use and sent back before anybody
answered is one line. One that waits for a person has a line of its own, and only while
it can be used. If a clean mark is taken back, the line goes, and it comes back as a new
one when the version is ready again. While nobody can ask the runs, the line says so and
offers no switch.

`noted` takes a line away and changes nothing else. Every change has a mark of its own that
is never given twice, and the line shows the command with it. So an old command takes no
newer line away.

What is not a change but holds now is said for as long as it lasts, by every session
start, by `versions` and by doctor: a version that does not work and stays, and one that
only stands in, each with the commands that settle it. `resolve` and `advise` do not
repeat that.

If no sync has read everything for more than a day, the session start says that no
version is judged and what settles it. A single page of a longer sync does not count, and
a first sync that never ends is as old as its beginning.

### How a line begins

Before the first complete sync of our own runs everything answers as before there
was a record: the newest listed version. Which command runs first after an install
does not matter. The first look that can judge takes the newest listed version
that has worked here, else the newest listed one that has not failed here. Only if all of
them have failed it is the newest one, and that is said. So a version that appears a minute
before the look gets a trial.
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

**Every newer version that was seen here is judged**, each by its own first sight and
its own runs, also one that stands in meanwhile. The newest one on trial gets the small
work. The newest one that passes goes into use. A version on trial goes into use when all
of this holds:

1. The hours under `[trial]` have passed since it was first seen here, 24 by
   default. That is the earliest moment, not a deadline. The next look after it
   decides, and every message about a trial says when that is.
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

That a version has worked here means that a run on it finished that it alone answered.
The first such run is written down with its name, without a word to anybody. If that run
is corrected later and no other one counts, the fact is taken back. A run that is only
too old to be kept takes nothing back.

**What plainly does not work here is sent back**, on trial or left behind long ago, whether
T3 lists it at that moment or not, also in the same look in which another one passes. So it
never stands in for anybody. A person's `back` does not land on one either, also while
nothing is judged. What it passed over is sent back in the same step, and the command says
so. The version
that everybody gets is left only for the newest older one that T3 lists, that has worked
here and that nothing speaks against. If there is none, it stays. So does everything that a
person chose and has not given back. Then `roster versions`, doctor and every session
start say so, with the commands that work, until somebody has settled it or it works again.

Whether a version that waits for a person still meets every condition is asked of the
runs each time. If a clean mark is taken back, it is no longer said to be ready, and it
is said anew when it is.

Limits, network failures and content filters are none of these. Whether a version
is better or worse at the work is shown by its counts and decides nothing here.
The order of lines is a person's and is not touched.

Nothing is recorded while the last sync failed, is more than a day old, lies in the
future or has pages left to read, and nothing about a line whose list in T3 is old
or cannot be used. `versions` and `upgrade` say which it is, with its way out, and a
person can decide at any time. Everything is read and judged once more inside the
transaction that writes a step, and the step names the list and the runs that it rests on.

A session that may only read the state, or that starts while another one writes
to it, says what is due. The next session that can write takes the step. While a sync
writes our runs, a session start takes no step and waits for nobody.

Going back changes only what is picked next. Threads that run on the version go
on with it, and a review that was assigned to it still counts when it is done.

The day is measured by the clock of this machine. If that jumps forward by most of
a day between the first sight and the decision, the day is too short. A finished
run and a clean hand-in are needed all the same.

### Where it is kept

The record is one table in `model-versions/steps.sqlite3` in the data folder of the
harness. Each row is a step: what happened, who did it, from which thread and why, and
**the whole line as it is from then on**. So readers take the last row of a line and
nothing else. A step is one transaction, begun before the last row is read. The order is
the number of the row, whatever the clock says. While somebody writes, readers get the
state before it.

A step of the rule rests on our runs, which are another record. So nobody can correct a run
between the last look at it and the step. **Whoever takes both locks takes that of our runs
first and that of the versions after it.** T3's lists are read before both, and the copy is
made after both. It has a lock of its own, so nobody waits for a slow disk.

After each step SQLite writes one copy of the whole record, `model-versions-copy.sqlite3`
in the state folder. If it cannot be written, the step counts all the same, the command
says so and ends with 1, and the next command tries again.

**If the record cannot be read**, each line gives the newest version that T3 lists, as
before there was a record. Nothing is written and nothing new is tried. A version that the
owner sent back can be served then, so every session start, doctor, `roster`, `resolve`,
`advise` and a team launch say so, with what helps:

- **It is damaged, or gone while there is a copy:** `harness roster restore`. That is the
  only thing that puts a copy in place. It looks at the record once more and changes
  nothing if it can be read again. It proves the copy first, keeps the old folder beside the
  new one and says up to which change the record goes now.
- **It is there and cannot be opened:** look at the disk and at the rights of its folder.
  A copy would not help, and it may be older.
- **There is no whole copy:** to begin anew, move the folder and the copy away.

A row that lacks something or has another form counts as damage, and a step like that is not
written. A letter that was changed inside a whole row is not noticed, nor is it if somebody
deletes the last row by hand.

A new version makes three to five steps, about 1 kB each. Ten lines with a new version
every month make about 500 steps a year.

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
