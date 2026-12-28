# Four numbers and verified deliveries for each project

Whether the harness helps isn't for an agent to say. `harness numbers` holds this week against the week before, for each project on all
machines. It also shows how many tickets passed their checks and went live. A version that makes one of the four numbers worse is found
without a person having to notice it.

```sh
harness numbers                                 # all projects of all machines
harness numbers --project shop                  # include gaps even when no ticket has proof
harness numbers --project shop --json           # days and both weeks of deliveries
harness numbers why                             # what got worse, the versions that can have done it, three examples
harness numbers did repaired "smaller changes"  # somebody has acted on a number
harness numbers count                           # count now (each night does it at 00:20 and 03:20 UTC)
```

## Verified ticket deliveries

The nightly count follows a ticket through two steps. Each ticket counts once per step, even if several agents worked on it or the
same evidence arrived from several machines.

1. **Accepted** means the work passed its technical checks and an independent review of the same revisions. A desk hand-in can also
   supply that proof when the agent skipped `harness work submit`. The changed paths must match the complete claim and the writer
   must have explicitly said `nothing`, `none` or `no` for `--not-done`. A changed hand-in, contract or file list needs fresh proof.
   The result counts in the week of technical acceptance.
2. **Verified live** also needs a successful live check for every required revision. Delivery counts in the week when both steps were complete.
   A close on Sunday and a final live check on Monday count in different weeks.

Where no mapped tests apply, a successful verification of the complete scope and an independent approval still need a completed
run of **all** the [ways](ways.md) declared in that commit. The machine that went the ways can be different from the writer's.
An untested receipt alone, a selection of ways, a later failed run or a run on a different revision gives no credit.

One release can deliver several tickets. For an earlier revision on the first-parent line from the previous version to the one
seen live, every verified path must have changed in that interval by that revision, at least one in that revision itself, and none
after it. A later overwrite leaves the delivery unconfirmed. Only the observed release counts towards unmatched live revisions.

When work moves, an earlier open record for the same ticket with the same order and complete file list can be superseded.
If records may describe different pieces, all are needed. An unresolved split makes the affected week's total unknown.
Reopening a ticket and closing it again between nightly counts leaves the reopening visible and its previously verified release
linked. Only the current delivery earns credit.

This measures delivery. Whether a person accepted the result or it helped them is unknown. There is no score, verdict or alarm for tickets.
The two weeks are the same seven finished UTC days and the seven just before them for every project. In each pair the newer week comes first.

- **Per day** divides verified deliveries by seven. **Median hours** run from the recorded start of work to verified delivery.
  The count alongside says how many deliveries had a known start. This is separate from the Git hours below.
- **Tokens per delivery** divides all the project's tokens in that week by verified deliveries in that week. Failed, open and abandoned
  work costs tokens too. This measures the cost of a week's output across the project. A single ticket may have taken more or less.
- **Open, unconfirmed, failed, reopened, withdrawn and rolled back** appear separately. A later correction can change an earlier week.
  Only recorded serious misses are known. Silence about them gives no assurance that none occurred.
- **Verified via desk hand-in** (`via_handin`) counts verified tickets that relied on the desk for at least one piece.
  Each counts once in the delivery week, even after several hand-ins. It is already included in the verified total.
- **Live revisions without an accepted match** (`unlinked`) count once by repository and exact commit, in the week of the live sighting.
  They earn no ticket credit. Even if the only known ticket was open, a release without a match leaves the week's delivery total
  unknown. Deliveries with complete proof still appear in the observed count.

`?` in the table and `null` in JSON mean unknown or undefined. Incomplete reports can show how many were seen while leaving the total
unknown. An empty record alone cannot establish zero deliveries. A missing token count or a gap in a week's usage leaves its cost per delivery
unknown, as does a week without a verified delivery. With a known delivery count and incomplete usage the table can also show
the minimum cost from recorded tokens (`minimum_tokens_per_verified`). For an interrupted turn only the last recorded step
may be known. The table flags weeks that cannot be compared. Machines that have never counted are listed separately. An
older report without ticket proof affects the projects and days it reports.

The overview skips empty ticket lines. `--project` matches names without regard to case and shows the gaps even for a small project.
In JSON each project has `outcomes` alongside `numbers`. Projects with too few cases for the four numbers have their own rows in
`little_outcomes`, with `project`, `repos` and the same fields. `now` and `before` give each week's dates, counts, rates, `reasons` and
`gaps`. `observed_accepted`, `observed_verified` and `observed_tokens` keep the known part when a total is unknown. `comparable` says
whether the weeks can be compared. `user_accepted` and `impact` remain `null`.

## The four

Lower is better in all of them.

| Number | What is counted | What it doesn't say |
|---|---|---|
| **objections**, of 100 answers | The labels of [the bench](bench.md#labels): an agent worked for at least 12 steps, a person answered, and a strong model says whether they object to its course. The only number that asks a model. | The mood of a person counts too. |
| **tokens** for a change that went out | All tokens of everybody in the project, by T3's own count, divided by the changes that reached the main line in the same days. What a model reads again at each step counts in full, and so do helpers inside a provider and summaries. A turn that was broken off counts with its last step. | A change can be large or small: whoever cuts the same work into twice as many changes halves it. So it needs weeks, and a single day says little. |
| **hours** from made to on the main line | For each change the time from its writing to the moment when it was on the published main line. The middle value. | How long the wish before it had waited, and when people could use it. See below. |
| **repaired**, of 100 changes | Changes that a small later one mended, and that had been made less than 48 hours before it. Git alone says it. | How many had a real fault: that is about half of them. It's there for comparing weeks, not for judging one change. |

### When a change counts as repaired

A later change on the line, made at most 48 hours after it, takes at least one line that the first one had written, these lines are at least a tenth of all that it
takes away, and it brings at most 500 lines. Moved lines, empty ones, brackets, comments and imports don't count.

**When somebody pushed or fetched plays no part in it.** Until 27 December 2026 two changes of one push never counted. The same history of the harness then gave 44 of 100
with each change pushed for itself, 23 with a push every six hours and 0 with one every three days. Now it gives 48 each time. Of 106 such pairs that a model read
without knowing which was which, those of one push were real repairs as often (25 of 49) as the others (22 of 57).

That was found on 265 pairs of changes from four repositories which a model had read and sorted: the rule finds 34 of the 38 real repairs, and
63 of 100 that it names are real. The 106 of 27 December say 44 of 100. What we tried before:

- **Any line touched again** says far too many. Most of it is work that goes on.
- **"fix" in the text of the commit** finds 5 of 57.

A change counts only if anything at all went out after it, in the same push or in the 48 hours after it. Otherwise a day on which everything stands still would look
like one without a fault. A fork has no main line of its own, so it gets neither this number nor the hours.

### When a change was on the main line

If it was pushed from the machine that counts, Git has noted the second. If that machine only fetches, it knows when the change was there at the latest. When it must have
been there at the earliest say its last look before that and the time when the first change of the fetch was put on the line. If the two are further
apart than an hour, and than a quarter of what these changes had waited, none of them gets hours, and the table says of how many nobody
knows it. The time of the commit alone would be wrong: a release of 300 changes that had waited for 20 hours would get none.

### Why it isn't "from the wish to use"

A program can't tell which wish a change belongs to. Orders quote sentences of a person that are weeks old, only a tenth of them
quote a recent one, and T3 knows the thread of one commit in four. The time since the person's last message would even get better when
they have to write more often. So the number is what can be known: from made to on the main line. For tickets with a recorded start and
live evidence, [delivery time](#verified-ticket-deliveries) covers the whole interval from that start.

### All projects together

A version of the harness reaches all projects at once. So the first row holds the objections in all of them together: there are more answers
each day, and a project that began last week has no week before of its own. The other three numbers differ too much between
projects to be one.

## Whom the picture of the program reaches

Below the four stand two lines for each project in which somebody began with [the picture of the program](where.md#everybody-begins-with-the-picture):

```text
  Began with the picture of the program: 41 of 44 conversations since 2026-12-28
  Of their first ten steps this week: 4.2 with a search by hand, 61,000 letters read (30 conversations). In the week before the picture: 5.9 …
```

- **Whether it reaches them:** all conversations of Claude and Codex that began since the first one had it, and in how many of them it really stands, also if it came late or after a rest of days.
  It is read from their own records, once an hour: what a hook has said there, and not a text that quotes it. One that T3 has handed out is a conversation of its own, and a helper inside one isn't.
- **Whether it helps:** in how many of the first ten steps somebody searched by hand (`rg`, `grep`, `find`, a glob, a listing), and how many letters came back in them. This week, of those that had
  the picture by then, against the week before it came, because everybody gets it. So a large difference says something, and a small one can come from other work or another model.
- **What isn't counted:** the way to the first change. Three attempts had to guess what a change is, from the answers of two providers and every shell command, and each time a reader found cases in which that was wrong.
- **Gemini** doesn't count: its records don't say what it was told.

## How sure it is

"Better" and "worse" stand there only with 20 cases or more in both weeks, and if days in any other order would show a difference as large in fewer than 1 of 40 cases
(`sure.shuffled`, exact). Everything else is "can't be told yet". Many weeks will say that, and it's the truth: one week has seven days.
A verdict from drawing the days again and again (`sure.drawn`) spoke up in 13 to 16 of 100 weeks in which nothing had happened.

What could make a week look better without being better doesn't count: the days that one of its machines hasn't told yet, and changes
after which nothing went out. Less than a million tokens for a change can be true of small ones, or others did the work from another project. So such
a number is shown, and never called better or worse than one above it. If others did only a part of the work, the tokens still look better than they
are. `repaired` ends two days earlier than the others, because it's known only then.

**A machine that no longer counts** and is still there holds nobody up for longer than two days. After that the others are held against themselves
without it, in both weeks, and the table and the lead's desk name it. If it had done a tenth of the tokens or more, there is no number for the tokens
until it counts again: the sum without it would look good. What went out is known to every machine that has the repository.

## What can't be counted

It says so, with the reason, and is never 0:

- **A project outside T3** is found by the folder in which its agents worked, and by its repository. It has objections, hours and repairs. Only T3 counts
  tokens, so it has none.
- **A project without Git** has objections and nothing else.
- **Answers whose folder is gone** count for a project only if just one has that name. Otherwise the night says how many count for nobody.
- **Answers from a folder that is there, but without a repository,** count for no project of T3, also if one has the same name. The night says how many.
- **A machine without Claude** collects its answers, and they stay unsorted. The table says how many, also of a project in which nothing is sorted yet.
- **A Mac** doesn't count at night, because there is no systemd. The table names every machine that was there in the last week and has never counted.

## When something gets worse

It rings if the two newest days (with at least 8 cases each) are both worse than the two weeks before, by more than chance, and a version
of the harness went out from the day before on. For objections all projects together count. Then whoever leads the harness gets one line on [the desk](desk.md) with the version, and
`harness numbers why` shows what was in each, with three examples: threads to open, or commits to look at. It stays one line until
something new gets worse, and goes when the number is as before or somebody has written down what was done (`did`). After that both days have to
be later ones, so that the repair had time to show. If nothing
gets worse, nobody hears anything.

With several versions on one day nobody can say which one it was. All of them stand there.

With the days of our own projects in random order it rang in about 5 of 100 nights, for objections or for the tokens of one project. "A fifth worse on two days" rang in 33.

What it can hear: with 40 answers a day it hears nine of ten times if objections double, and one of three times if they rise by half.
A smaller change shows in the weeks, not in two days.

## Where it is kept

- Each machine counts its own finished days (UTC) into `numbers/own.json` in the state folder. It keeps sums, IDs of threads and commits,
  and the evidence for delivery in `results`, without anyone's words. Six weeks stay. The last days are counted again, because a repair shows later.
  Delivery evidence is refreshed for the full window so earlier corrections reach the table. When the way of counting changes (`days.RULE`), all six weeks
  are counted anew as soon as the version is there, and what a machine has counted by an older rule isn't held against ours.
- A private part of that same file holds opaque turn keys and amounts. Recounting the same turn replaces its amount, even for
  a downward correction. Missing turns retain their last observations once, with a gap on the affected day. When an older
  subtotal has no turn keys and differs from the recount, the larger observation stays with a gap, since the two may overlap.
  If T3 disappears, the other counts continue.
- The exchange between machines (`neighbours_list`, part `numbers`) leaves out the private turn data. Its optional `results`
  carries opaque scope and file keys, revisions, outcomes and times. It includes no hand-in text, file names or way commands.
- Two folders are the same project if they share more than half of their repositories, known by their first commit. Answers and
  tokens add up. What went out comes from the one machine that has looked most often in the last week, and what it doesn't know from the next one.
  What had to be repaired is known two days later, so a machine that hasn't counted since can't say it of its last two days. Those come from another one.

## The data for a page

`harness numbers --json` gives for each project:

```json
{
  "project": "shop",
  "until": "2026-12-26",
  "line": "worse in hours until it is out, the other 3 can't be told yet",
  "numbers": {
    "hours": {
      "value": 6.2, "before": 1.4, "cases": 118, "cases_before": 131, "verdict": "worse", "until": "2026-12-26",
      "title": "Hours from made to on the main line", "of": "changes",
      "sentence": "Half of the changes were on the main line within 6.2 hours after they had been made. The week before it was 1.4, and that is more than chance."
    }
  },
  "days": [{"day": "2026-12-26", "objections": 20.0, "tokens": 31.5, "hours": 6.2, "repaired": null}]
}
```

`sentence` is for a person who doesn't know the harness. `null` means that nothing was counted, never zero, and then the sentence says why. `stopped` names the machines that are left
out and since when, `no_hours` how many changes of the week came with too late a fetch, and `silent`, beside `projects`, the machines that never count. Beside `projects`, `versions` has
how many versions of the harness went out on each day.

## What it costs

Sorting takes about 1,000 tokens for an answer. The last line of `harness numbers` says what a week took, also what somebody sorted by hand. Before 27 December 2026 that
wasn't noted, and the line says so. Counting asks no model. The first night reads six weeks of each repository, up to a minute for a large one, behind everybody
else. After that the Git counts refresh the last days. T3 is asked for turns in the six retained weeks using the thread index,
so a later correction can still reach either week.

## When a number goes

A number on which nobody has acted for 60 days isn't shown any more. Ten days ahead the table says so, and a week ahead whoever leads the
harness gets a line. `harness numbers did NUMBER WHAT` keeps it.
