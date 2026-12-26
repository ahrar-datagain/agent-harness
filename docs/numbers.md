# Four numbers for each project

Whether the harness helps isn't for an agent to say. `harness numbers` holds this week against the week before, for each project on all
machines, and a version that makes something worse is found without a person having to notice it.

```sh
harness numbers                                 # all projects of all machines
harness numbers --project shop --json           # one of them as data, with each of its days
harness numbers why                             # what got worse, the versions that can have done it, three examples
harness numbers did repaired "smaller changes"  # somebody has acted on a number
harness numbers count                           # count now (each night does it at 00:20 and 03:20 UTC)
```

## The four

Lower is better in all of them.

| Number | What is counted | What it doesn't say |
|---|---|---|
| **objections**, of 100 answers | The labels of [the bench](bench.md#labels): an agent worked for at least 12 steps, a person answered, and a strong model says whether they object to its course. The only number that asks a model. | The mood of a person counts too. |
| **tokens** for a change that went out | All tokens of everybody in the project, by T3's own count, divided by the changes that reached the main line in the same days. What a model reads again at each step counts in full. | A change can be large or small. So it needs weeks, and a single day says little. |
| **hours** from made to on the main line | For each change the time from its writing to the moment when it was first seen on the published main line. The middle value. | How long the wish before it had waited, and when people could use it. See below. |
| **repaired**, of 100 changes | Changes that a later one had to repair or take back within 48 hours. Git alone says it. | It's right for 6 of 10 single changes. It's there for comparing weeks, not for judging one change. |

### When a change counts as repaired

A later change within 48 hours takes at least one line that the first one had written, these lines are at least a tenth of all that it
takes away, and it brings at most 500 lines. Moved lines, empty ones, brackets, comments and imports don't count.

That was found on 265 pairs of changes from four repositories which a model had read and sorted: the rule finds 34 of the 38 real repairs, and
63 of 100 that it names are real. What we tried before:

- **Any line touched again** says 25 to 64 of 100, where 3 to 22 are true. Most of it is work that goes on.
- **"fix" in the text of the commit** finds 5 of 57.

A change counts only if anything at all went out in the 48 hours after it. Otherwise a day on which everything stands still would look
like one without a fault. A fork has no main line of its own, so it gets neither this number nor the hours.

### Why it isn't "from the wish to use"

A program can't tell which wish a change belongs to. Orders quote sentences of a person that are weeks old, only a tenth of them
quote a recent one, and T3 knows the thread of one commit in four. The time since the person's last message would even get better when
they have to write more often. So the number is what can be known: from made to on the main line. Once a project says what is live
(piece 7 of [the plan](plan.md#7-finished-means-live)), the end of it moves there.

### All projects together

A version of the harness reaches all projects at once. So the first row holds the objections in all of them together: there are more answers
each day, and a project that began last week has no week before of its own. The other three numbers differ too much between
projects to be one.

## How sure it is

"Better" and "worse" stand there only with 20 cases or more in both weeks, and if days in any other order would show a difference as large in fewer than 1 of 40 cases
(`sure.shuffled`, exact). Everything else is "can't be told yet". Many weeks will say that, and it's the truth: one week has seven days.
A verdict from drawing the days again and again (`sure.drawn`) spoke up in 13 to 16 of 100 weeks in which nothing had happened.

What could make a week look better without being better doesn't count: the days that one of its machines hasn't told yet, changes
after which nothing went out, and a week in which others did the work from another project (less than a million tokens for a change). If they
did only a part of it, the tokens still look better than they are. `repaired` ends two days earlier than the others, because it's known only then.

## When something gets worse

It rings if the two newest days (with at least 8 cases each) are both worse than the two weeks before, by more than chance, and a version
of the harness went out from the day before on. For objections all projects together count. Then whoever leads the harness gets one line on [the desk](desk.md) with the version, and
`harness numbers why` shows what was in each, with three examples: threads to open, or commits to look at. It stays one line until
something new gets worse, and goes when the number is as before or somebody has written down what was done (`did`). After that both days have to
be later ones, so that the repair had time to show. If nothing
gets worse, nobody hears anything.

With several versions on one day nobody can say which one it was. All of them stand there.

With the days of our own projects in random order it rang in 1 or 2 of 100 nights. "A fifth worse on two days" rang in 33.

What it can hear: with 40 answers a day it hears nine of ten times if objections double, and one of three times if they rise by half.
A smaller change shows in the weeks, not in two days.

## Where it is kept

- Each machine counts its own finished days (UTC) into `numbers/own.json` in the state folder: sums, IDs of threads and commits, and no word
  of anybody. Five weeks stay. The last days are counted again, because a repair shows later.
- The exchange between the machines takes that file along like everything else (`neighbours_list`, part `numbers`). There is no second store.
- Two folders are the same project if they share more than half of their repositories, known by their first commit. Answers and
  tokens add up. What went out comes from the one machine that has looked most often in the last week.
- A Mac doesn't count at night, because there is no systemd.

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

`sentence` is for a person who doesn't know the harness. `null` means that nothing was counted, never zero. Beside `projects`, `versions` has
how many versions of the harness went out on each day.

## What it costs

Sorting takes about 1,000 tokens for an answer. The last line of `harness numbers` says what a week took. Counting asks no model. The first
night reads five weeks of each repository, one to three minutes for a large one, behind everybody else. After that only the last days.

## When a number goes

A number on which nobody has acted for 60 days isn't shown any more. Ten days ahead the table says so, and a week ahead whoever leads the
harness gets a line. `harness numbers did NUMBER WHAT` keeps it.
