# Where the pieces of a version meet

Every piece has had a reader of its own, and still a version can break: one piece takes for granted what another one has changed
meanwhile. No reader of a single piece can see that. So a version of several pieces gets one more short reading, only of the places
where two of them meet. This command writes the order for it. It starts nobody and keeps nothing.

```sh
harness reach START..END --pieces pieces.txt          # the order, ready for the reader
harness reach START..END --pieces a.txt --pieces b.txt  # one list for each version since START
harness reach START..END --pieces pieces.txt --json   # needed: true or false, why, the pairs, and the same order as text
```

- **START is the last version whose seams were read,** not the last version. Five versions in an hour with one writer each would
  never be read otherwise, although five pieces meet in them.
- **Give the lists of older versions as well** if a branch can be older than START. Without them their commits are named, but not whose
  they are.
- **END is the version.** Both have to be said, because nobody knows here what was read last.

## The list of the pieces

```text
# a remark
commit 40-letter commit of the version
NAME = OWN > IN IN IN
```

- `IN` are the commits of the piece as they are in the version, the oldest first.
- `OWN` is the commit that the reader of the piece had. **Leave out `OWN >` only if the piece came in exactly as it was made.** If a
  commit was made at one time and came here at another, Git shows that, and the list isn't believed.
- One list for each version, and all of them can be given at once. The same piece can stand in two lists and grow, but no commit in
  two pieces. A commit that isn't in the version, or that Git doesn't know here, is refused.

## Who meets whom

**Two pieces meet if at least one of them is new since START, and neither was written on top of the other.** On top means: what the
piece was begun with already held the other one. That covers three days that have happened:

| The day | What the rule says |
| --- | --- |
| Five versions, each with one writer | All five are new since the last reading, so each meets the others that it didn't stand on |
| A branch from the morning comes in at noon, and two versions went out in between | It also meets what is in START already, if that landed after it was begun |
| The version below was read, and one piece came on top | Only that one counts, against all that it wasn't written on |

Git knows with what a piece was begun, because its own branch still has its first commit: also if the piece landed as one commit, or
took in the line halfway. A commit that was moved is known again by who made it, when, and under which title. **That is why `OWN`
matters.**

**Where nobody knows it, the piece is always read, and it counts as meeting all others.** Then `why` and the order name it. That is so if
the list doesn't name `OWN`, if it isn't here, and **if the first commit of the branch was moved or changed after it was made**. Its writer
may have begun in front of something that now lies below it, and no date shows that. On 12/25/2026 it was so for 5 of 15 pieces. Of what is
older and in no list, only what surely landed later is shown then, and the order says so.

**What leaves no trace:** a branch that somebody made into one new commit after it had been brought onto something later, or that a button
made into one commit, as GitHub does it. It looks like work that was begun there. So "nothing to read" also says which pieces only the
list vouches for.

**New commits that belong to no piece are always a reason to read.** Somebody made them, and nobody can say who. So is a new merge in which
somebody wrote what neither side had.

## What the reader gets

1. The pieces with their commits, those that belong to nobody, and merges in which somebody wrote what neither side had. The range begins
   after START, so all that came before it and matters is named one by one.
2. For each pair, where to begin: files that both changed, places that name what the other one changed (tests too), changed files that
   use a changed file, and rare names in texts of both, such as tables. Twelve rows each, `--json` has all.
3. Seven questions that no list answers, and how to try something without touching anything real.
4. What a finding has to say. **A CRITICAL or HIGH holds the version, tried or not.** The reader tries it first. What they can't try
   goes to the writer of the piece with the words "not tried", and after 20 minutes without a trial to the lead.

**The lists only say where to begin.** An empty one doesn't say that two pieces don't meet, and the order never says so. They don't see
what goes through an object or a stored file, what a piece has taken out, or two rules for one question. The names in texts are shown
here, unlike in [the list of forgotten places](reach.md), because the reader has the program open anyway. What looks like a secret isn't.

How good they are, on two versions that somebody read without them on 12/25/2026 (these readings are not kept in this repository):

| | Serious findings at a place that the lists name |
| --- | --- |
| The first version, judged with the findings in hand, so it says little | 6 of 6 |
| **The second one, with lists that were made before there was a verdict** | **2 of 3** |

By chance it would be about one in nine: so many of all pairs of changed program files were in the lists. The third finding, and one
that was less serious, lay between a new piece and one from before START. The lists of that day had no older pieces. Now they do, and
name both places. What one piece forgot to ask, because another one had just brought that rule, no list can show. That is why the
questions are there. These are two versions of one project. In a public one with 41,000 files in TypeScript the lists name the right
kind of places too, in 36 seconds, but there is no reading to compare them with.

## For a program

`seams.look(repo, start, end, lists)` says if a reading is needed (`needed`, `why`) and has the lists. `seams.order(…)` gives the text and
refuses with `seams_nothing_meets` where there is nothing to read. `lists` are the texts of the files. With `quick=True` `look` only says
who meets whom, in a fraction of a second. The lists take about ten seconds in this repository. Whoever gets a refusal or no
answer counts it as "needed". The order has neither the number of the reading nor how the verdict is written: that belongs to
[the readings](readings.md).
