# Our own pull requests that somebody has forgotten

A pull request of ours can lie open for days with conflicts or red checks, and nobody says so. T3 stops looking at one
once its thread is settled. So GitHub is asked once a day, and whoever it belongs to hears it.

## What a thread reads

At its next turn, once a day, one line for each:

> Your pull request https://github.com/OWNER/NAME/pull/12 "Its title" has conflicts and has red checks. No commit or
> comment from us for 38 h, seen 3 h ago. Go on with it, close it, or write `on hold until YYYY-MM-DD` into its text.

Nobody is woken for it, and nothing is ever written on GitHub. It is said again a day later at the earliest, and only if
GitHub was asked meanwhile: what was seen yesterday may be repaired today.

| Who hears it | When |
| --- | --- |
| The thread that has linked it in T3, on whichever machine it is now | It is open |
| An open thread on the same branch, in a worktree of its own | The one that linked it is closed, or there was none |
| The thread that the closed one worked for | It is open, and nobody is on the branch |
| Only the lead | None of these |

**The lead sees all of a project** in `harness radar`, each with who hears of it. `harness brief` has the first three, in
the main folder of the project only, because the lead works there. At the start of a session whoever leads there reads
the same one once a day. `harness radar pulls` has each of them.

**What is older than 60 days stands in one line together, with the number.** Nobody does something about each of them, and
in lines of their own they would hide the others.

## Leaving one alone

```bash
harness radar pulls                                        # each one, with its address
harness radar pulls leave URL [URL ...] --until 2027-01-15 # nothing more of it until the end of that day
harness radar pulls leave URL [URL ...] --for-good
harness radar pulls again URL                              # takes it back
```

That is said once, holds on all machines, and is kept in the harness. Nothing of it is seen on GitHub. If two machines
say different things, the later one counts. `harness radar` counts those that are left alone. A day ends at midnight UTC,
so that it is the same one on machines in several countries. If the file with these decisions is damaged, nobody writes
over it: all pull requests are shown again, and `harness radar` names the file.

## What counts as forgotten

| What | After |
| --- | --- |
| Conflicts, or a check that has failed | 24 hours |
| Nothing wrong and nobody goes on: a draft, changes that somebody asked for, one that could be merged | 3 days |
| Nothing wrong, and it waits for a review or for somebody who may merge | 7 days |

**The time runs from our own last commit, comment or review.** To put the commit of somebody else on the branch counts as
well, as a rebase does. GitHub's own time of the last change also counts a label
that somebody else has put there. Since when there are conflicts GitHub does not say, so the line does not either. A
check that was skipped or called off, or that a maintainer has to release first, has not failed. The first two numbers
come from 47 merged pull requests of ours: 46 of them were merged within eight hours.

A project sets its own times in `.harness.toml`. `old_days` is the age from which on they stand in one line:

```toml
[pull_requests]
trouble_hours = 24
quiet_days = 3
review_days = 7
old_days = 60
```

**One that is meant to lie can also say so itself**, with a label `on hold`, or in its text with `on hold until 2027-01-15`. It
is left alone until the end of that day, and from then on the time runs again. A date that nobody can read counts for
nothing, and the line says that. `harness radar` counts those that are on hold.

## How GitHub is asked

- **With plain `gh` from inside each checkout of the projects in T3.** It uses the account that belongs to that checkout.
  Nothing here chooses an account, reads a token or writes down which account it was. A sign-in that a thread has in its
  own environment is left out.
- **Once a day, and each account once**, however many checkouts use it: a short question for each checkout, and one for the
  open pull requests of the account. That costs a few of the 5,000 points that an account has in an hour.
- If GitHub is still working out whether there are conflicts, it is asked a second time five minutes later, and no third.
- If GitHub refuses, nobody tries again before the next day. What was known goes on for a week, and says how old it is.
- It happens beside the looks at [who works where](neighbours.md), so only on a machine where somebody works, and none of
  them waits for it. With 26 checkouts and three accounts it took 42 seconds one after the other on a busy machine, so now
  four are asked at a time, and after two minutes at the latest it is over for that day. The other machines hear it with
  the list.
- Only up to 200 open pull requests of an account are read. `harness radar` says how many more there are, and how many
  came in a form that nobody could read.

**A repository that cannot be asked for is named** in `harness radar`, with the reason: no `gh` there, `gh` is not signed in
for it, GitHub has not answered, or something went wrong here. Not if another machine can, and not in the first two days if
it was possible before.

**`harness radar pulls` accounts for every repository of the project**, so that none is missing without a word: when GitHub
was asked for it last, that there is nothing to ask for (no remote on GitHub, no commit yet), that Git cannot read it, or
that nobody has asked yet. An answer without a forgotten pull request is an answer as well. Two checkouts of the same
repository are one, and it names both:

> GitHub was asked 3 h ago for app (also in app-2).
> Not asked for, because there was no remote on GitHub 3 h ago: mirror.

`harness radar config --disable` in a project leaves all of it out, also if its account is asked for another project.

## What is never said

- Anything about pull requests of others. Only those are asked for that our own accounts have opened.
- That somebody else is late. The line speaks of what we did last.
- The name or title of one that belongs to no project on this machine. It is only counted.
