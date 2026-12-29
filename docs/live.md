# Finished means live, seen running

What is finished goes live by itself, counts only once it has been seen there, and goes back by itself if it is worse. A project says how
in its `.harness.toml`. Without that table nothing happens.

```sh
harness live                  # five lines: live, ready, on its way, what went back, what waits and why
harness live go               # put out what is ready now, and with --unseen also if nobody could go its main ways
harness live yes [LIVE-ID]    # the person's yes, or the lead's
harness live no LIVE-ID WHY
```

## Say how your project goes live

```toml
[live]
# $COMMIT is what goes out, $LIVE what was there before, $PLACE only if it is for one place.
put    = "git push production $COMMIT:refs/heads/main"
seen   = "curl -fsS https://example.org/version"    # prints the commit that is live, or a line NAME COMMIT for each place
back   = "git push -f production $LIVE:refs/heads/main"
look   = "make look"                                # prints a line for each thing that is wrong, and ends with 1 then
quick  = "make lint"                                # whatever takes seconds and has to be right before anything is sent
# Whatever takes minutes and has to be right, on the files of exactly this version. It runs beside the main ways, and before a piece comes onto the line.
check  = "trap 'rm -rf $d' EXIT; d=$(mktemp -d) && git archive $COMMIT | tar -x -C $d && cd $d && make check"
yes    = "nobody"                                   # who says yes: nobody, the lead or a person. Without it: the lead
read   = "each"                                     # each commit needs its reader's yes. "landed": what is on the line is read
on     = "servername"                               # the machine that does it. Without it: the one with the commits of all
line   = "main"                                     # the main line. Without it: the one that the repository names. "origin/main": it lies at GitHub
limit  = "30m"                                      # for `put`
aside  = ["docs/", "tests/"]                        # what nobody meets. A version of nothing else isn't put anywhere
```

`put` and `seen` are needed. Everything runs in the project's main checkout, only `quick` in a folder with just the files of the new version. If the project's own pipeline puts out each merge, `put` can
wait for it, and `seen` still says whether it has arrived.

With a `line`, Linux [removes a finished thread's T3 checkout](parity.md#what-cleaning-up-removes) after two days unless someone still uses it, Git is busy, work is unsaved or a check is uncertain.

## What happens then

1. **Ready** is the newest commit of the main line in which everything has its [reader's yes](readings.md). Documents, colours and what stands in
   `aside` need none. Where [only what has its yes comes onto the line](parity.md#onto-the-line), `read = "landed"` says so. A reader's no
   stops it there too, also if another one has said yes. Then only `harness live go` by hand sends it. With a `line`, only an assigned reader's no counts. It holds the whole refused range pushed directly onto the line. For a [joined piece](parity.md#onto-the-line) the harness checks a reversal and sends the next version without it. It asks once more right before `put`. The look [every minute](neighbours.md) starts it. What becomes ready while a version is on its way
   goes with the next one, all together.
2. **What takes seconds comes first:** the commands above are there, and the layout and lint of the whole tree, the lock file and `quick` are right. What was wrong
   in the live version already stops nothing. In a [protected public repository](protect-a-repository.md) the leak scan comes as well.
3. **[The main ways](ways.md)** of the old and the new version, side by side on [whichever machine has room](ways.md#where-they-go), before everything else that
   waits there. `check` runs at the same time, and what it says against the version stops it as well. A way that fails now and didn't before, on two machines, stops it before anybody meets it. `harness live` says where they are gone, or what they wait for and since when.
   **If nobody could go a single one of them,** nobody has looked at this version, so it doesn't go out. That is said once, and it is tried again every ten minutes, without a new commit.
   It is the same by hand. Whoever has looked themselves sends it with `harness live go --unseen`, for example where the old version is what is broken. Then the version keeps the line that
   nobody has gone its ways, and who has sent it. What fails still stops it.
   The same if something of point 2 comes to no end, or if `check` or `put` ends with 75, which says that nobody could look and nothing was sent. If only one of several can't be gone, the version goes out and the lead reads which one.
4. **`put`, then `seen`.** "Out" is only what `seen` says. If it isn't running after ten minutes, the writer and the lead hear it, with the last line
   of what failed.
5. **`look`** at once and after 1 and 2 minutes, then after half an hour, one and two hours. Something counts only if it wasn't there before `put` and
   is still there ten seconds later.
6. **If it is worse, `back` runs by itself,** `seen` says whether that has worked, the lead gets one line and the writer gets the piece back. If only one
   place is worse, only that place goes back. The version stays barred until a commit says `Mends: LIVE-ID` or takes it back. If it couldn't go back and is
   still live, nothing else goes out on top of it until then.

**What a version that is live still leaves open,** each to whoever can say something about it, and never as something that is stuck:

- **Something else comes out of a main way, and nobody had asked for it:** one message to each thread that has handed in something of this version, on
  any machine, with the old and the new line. Did you mean that? Then there is nothing to do, because the next version is compared with this one. If not, it is
  repaired the same day. The lead has it only if none of them can be reached.
- **Only one machine has seen it, and the next one hasn't:** it stays in the record of the version (`harness live --json`) and wakes nobody.
- **What a person or the lead still has to do,** such as a file that `look` names, or a place that didn't get it: one line on the lead's desk that can wait. The next
  version takes its place, and if that leaves nothing open, the line goes.

**The next version is looked at while the last one is watched.** Points 2 and 3 then compare it with the one that is watched, in a program of its own that never
sends anything. If something is wrong with it, its writer hears that at once. It goes out as soon as the last one has ended well, and what goes back takes it along: it
counts only as what follows that one. What gets ready after it is looked at too, while there is time, and otherwise while the next one is watched. So a version that is
ready goes out without waiting for one that came later.

**What somebody sends or takes back by hand meanwhile stays,** in each place for itself. It is asked again what is live, right before `put` and before `back`:

- Somewhere another version runs than when it was looked at first: nothing is sent, and the run ends as "not out".
- It is worse, and somebody has sent another one to some places: `back` runs only for the places that still have this one. If it doesn't know `$PLACE`, the lead decides.
- It runs nowhere any more: nothing is taken back. If the version before it is there again, this one counts as gone back and waits for its repair.

A place that was away gets what is live as soon as it answers. But nothing goes there by itself if somebody has sent something by hand meanwhile, to this place
or to another one. The lead hears that once, and the next version goes to all places again. By hand counts, at a place that nobody could see, what the
version doesn't contain, and what is older than what was seen there last before this version. At a place that had the version, it is by hand as well if the one before runs there
again and the harness hasn't taken it back itself.

**It never goes back over a change of stored data** (`migrations/`, `alembic/versions/`, `db/migrate/`), because that could lose what was written since.
Then the lead is asked at once. The same if nobody can say whether it is worse.

**A person's yes** is asked for once, in one sentence, about everything that is ready then. The answer counts wherever it is given: in the thread, on the desk
or in the ticket. What is ready later waits for the next question.

**A line of `look` can be a step** that only a person can do: `NAME: STEP approve the new entry`. Then the version stays, and the lead gets that line once.

**A place that is switched off** is no fault: `seen` prints `NAME away: why`. If `put` knows `$PLACE`, it is asked every ten minutes whether it answers again, and then gets what is
live, or gives back what went back meanwhile. Otherwise it gets the next version.

**After a reader's second no** for one piece, the lead hears which of its commits could go out now: those that no finding is about and that share no file with
the others. A third round is then only for the rest.

## The harness itself

The harness is brought out by the same command. This is its table:

```toml
[live]
put   = "harness release put $COMMIT $PLACE"
seen  = "harness release seen"
back  = "harness release back --to $LIVE $PLACE"
look  = "harness release look"
check = "harness release ready $COMMIT"
yes   = "nobody"
read  = "landed"
line  = "main"
limit = "40m"
aside = ["docs/", "AGENTS.md", "README.md", "CONTRIBUTING.md", "limits.toml", ".harness.toml", "ways/"]
```

**A new name in this table lands one version after the code that knows it.** The version that is live reads the table first, refuses a name that it doesn't know, and then nothing goes out any more.

`harness release ready` checks the commit and makes its package, beside the main ways and while the last version is still watched. `harness release put` then opens a pull request for it,
moves the published `main` forward to it, and sends the package to all machines of `host.toml` at the same time. Without a package it checks first.

- **The pull request** has the titles and texts of the commits, and a branch of its own that goes again once `main` is there. If it can't be opened, the version goes out all the same,
  and the lead hears why. If `main` itself can't move forward, nothing is sent.

- **The check** is the [release check](release-check.md), the rules, and the package, which is built, looked at and tried in an
  empty home. All of it at once and wherever there is room: on a machine with room the package takes 10 seconds, and on a busy one more than a minute. Only what needs the history and the
  private names stays on the machine that sends. Red is
  red, and a run without a result is never green. There are [no tests to keep](release-check.md#no-tests-to-keep).
- **A step that took too long says nothing about the version,** only about whoever was busy then. So it isn't held, no lead is asked for anything, and it is tried again
  by itself. The limits of the steps are there only so that nothing hangs for ever.
- **Each machine decides for itself** (`version_there.py`). It builds the new program out of a copy of its own and the package, with the checksums of the lock. Then it asks the old
  and the new one the same 13 questions at the same moment, on a copy of its stores: does each end, answer, and take no more than half as long again? What is worse there isn't taken. Three
  of them are the way back itself: `harness live`, `release seen` and `release back`. A version that can't do these is taken nowhere, whatever the old one could.
- **After the change it looks again:** `harness doctor` in full, the hooks, the skills, and in the hours after it whether the hourly look still runs and whether conversations are
  summed up far more often than the day before. Then it goes back by itself, also if whoever sent it is gone. That takes about four seconds, because the old program still
  lies beside it. The last five do.
- **By hand, if the command itself is broken:** `ls -d ~/.local/share/agent-harness/runtime-before-*` shows the versions of before, each with eight letters of its commit. With these, here
  `1a2b3c4d`, any Python goes back, because this file needs nothing else:
  `python3 -I ~/.local/share/agent-harness/runtime-before-1a2b3c4d/*/lib/python3*/site-packages/harness_core/version_there.py back 1a2b3c4d`
- **If more machines refuse it than take it,** the version is wrong and not a machine, so it goes back everywhere.
- **A new entry that Codex wants approved** is no fault of the version, and nothing approves it by itself. The machine where it waits says so on the desk of the lead, once and until it is
  done: what, where and how. So the version doesn't say it as well.
- **A checkout of the harness on that machine** moves forward as well, if it is on `main` and nobody has open changes in it.
- **What the release check holds back,** such as a new author, the lead can take as it is: `harness release accept COMMIT DIGEST`. The refusal says both.

What it doesn't see: a fault that shows only in what agents get to read, in a command that is none of the 13, or on a day of the week. Of 13 versions that had broken something in the
seven days before, four would have gone back or been said within a minute and one after half an hour, two more probably, and six not. Of twelve harmless ones none would have gone back.
