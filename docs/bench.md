# The bench: a change is tried on real work first

Nobody has to believe an agent who says that the harness has got better. `harness bench` runs a part on moments that really
happened, in projects it wasn't made for, and looks at what the person wrote next.

```sh
harness bench collect                               # moments from what agents have recorded on this machine
harness bench label                                 # what the person's next words mean, once for each moment
harness bench try my_part.py:look --at end          # a new part against saying nothing
harness bench try my_part.py:look --old old.py:look # new against old, on the same moments
harness bench try my_part.py:look --second          # the sample that is kept apart
harness bench check-the-judge                       # another company's model judges 40 again
harness bench halves NAME --since 2026-12-27        # threads with a part against threads without it
```

Each of them takes `--json`.

## A moment

A person had asked for something, an agent worked on it for at least 12 steps, and then the person wrote again. Its form stands in
[the plan](plan-background.md#a-moment).

- **What the person typed** comes from the list that the harness keeps anyway (`shared_words`), never from the recording: there
  a lead's message to a helper looks the same. So conversations in which no person has typed anything are not read.
- **Which conversation belongs to which thread** T3 says. When a thread gets a new conversation, T3 forgets the old one. Then the
  same words at the same time show it. The same words alone don't: leads hand them on to helpers.
- **Where the steps come from:** for Claude and Codex from their own files, also outside T3. For every other provider, such as Antigravity, from T3, which keeps them for
  all. Outside T3 nobody reads those. In 15 days people had written 326 times to agents of Antigravity on one machine, and until 27 December 2026 none of it was here.
- **`ended`** is true only if the agent's turn was over with that message and nothing came after it. Claude says so with
  `stop_reason`, Codex with `task_complete`, and T3 with a run that is completed.
- **A copied conversation** repeats its steps with their old IDs. Each counts once, in the thread where it was done.

The first run reads the last 60 days. After that only what is new in each file is read, so a day takes well under a minute. Four
programs read side by side, behind everybody else.

## Labels

A strong model sorts each moment once: `A` the course was wrong, `B` something else was wrong, `C` no objection. For `A` a second
question asks about what: an earlier word was `ignored`, misread (`meant`), the agent `waits`, it did something `unasked`, or it
chose the wrong `way`.

Ten moments go into one question. On 100 moments of the first trial:

| How it was asked | Objection or not: the same | Tokens each |
| --- | --- | --- |
| One by one, a second time | 99 | 1,650 |
| **Ten at once** | 95 to 97, erring to both sides alike | 860 |
| Twenty at once | 96 | 810 |
| Ten at once, "about what" in the same question | 93 to 96, finds too many objections | 890 |

So a label is right for a share over many moments. For a single one it can be wrong in 3 to 5 of 100.

Another company's model sorted 40 of them again and said the same in 34. Of our 16 objections it found 11, and none that ours had
not found. The other five lie on the border, such as a "no" in the middle of an answer. So **the shares are good for comparing, but
rather too high**: counted by the other model they would be up to a third lower.

## Trying a part

A part is a Python function that takes a moment and returns what it would have said to the agent:

```python
def look(moment):
    return {"points": [{"do": "Install it now."}], "tokens": 2500, "seconds": 4.8}
```

No point: it stays silent. `error` with a reason: this moment doesn't count, for the old side either. A reader fits this form, and
so does a hint or the choice of a moment for a text. **It never sees what the person wrote next**, nor the label.

- **Which moments:** 96, half with an objection as far as there are so many, from every project the same number as far as it has
  them, never two from the same two hours of a thread. Those with an objection to something else than the course are among the others.
- **They count as often as they really happen.** At real ends of a turn 16 of 100 moments have an objection, and in a sample up to 50. So each stands for as many as
  there were of its kind in its project. A reader that hits 60 of 100 objections and interrupts 25 of 100 others for nothing does harm, and was called "better" before that.
  If of one of the two kinds none was tried in a project, nobody knows what the part does there: it shows no gain, and counts for neither side.
- **Two samples:** each two hours of a thread belong to one of them for good. Whoever works on a part uses the first one as often
  as they like. What any trial has seen of the second (`--second`) is used up, whatever the part was called and in whichever file it stood. Only if both trials say what
  they are for (`--about reader`) may another matter use it again. A change counts when both say the same.
- **Was a point worth it?** A model looks at the person's next six messages: did they come back to that very thing themselves
  (`again`, or `go` for a permission), did they not (`no`), or was the point wrong (`off`)? It has to copy the words that say so,
  and the program looks whether they stand there. It doesn't know which side a point is from.
- **`no` doesn't mean useless.** The person may simply not have asked again. So the share is a lower bound, and good for comparing.
- **By kind:** if the points have a `kind`, the answer says for each kind how many were worth it.
- **Better or worse:** a point to which the person came back counts one, any other one minus one. So a part has to be right more
  often than not. Each number has the interval in which it lies in 95 of 100 cases. If that holds zero, the answer is "can't be told".
- **A thread is one case,** however many moments it has given: of 96 moments the largest three threads had 45. And sums that go up and down by chance alone must come out
  as far in fewer than 1 of 40 cases (`sure.signs`), which takes at least six threads in which old and new differ. With parts that brought nothing "better" came out in 2 to 3 of 100
  trials like this, and in 4 to 11 with each moment for itself.
- **The rule:** better for certain over all projects together, a gain in at least two of them, and worse for certain in none. In a
  single project there are hardly ever enough moments to be certain. The project a change comes from is left out (`--from`).

The last line of the answer goes into the commit. It names no project.

## Checking the judge

`check-the-judge` writes 40 cases into a file and prints the order for a child of another company. The child writes its answers
beside it, and `--answers FILE` compares. In fewer than 8 of 10 the same: the question for the judge is wrong, not the part.
Another part can mislead the judge in another way, so it is done for each. `check-the-judge labels` does the same for the sorting.

The question that the judge gets now came out of this. With the one of the first trial the two agreed in 29 of 40 cases, and ours
saw the person come back twice as often. With the present one, on 40 cases of the other sample, they agreed in 39: 25 times on a
`no`, and 14 times on one of the other three.

## Two halves

What is finished is on for everybody, and is held against the week before (`harness reader`, `harness compact packets`, `harness numbers`). Two halves are for
what nobody knows yet whether it is any good, and what a recording can't tell. [Our own texts](listener.md#what-changes-nothing-goes-by-itself) are tried like that:

```python
from harness_core import halves

# The same answer on every machine, for as long as the thread lives.
halves.with_it("hint", thread_id)
```

This is the only place that decides it. Each part divides anew, or the threads with one part would have all the others too. A part
that counts pieces instead of threads gives the ID of the piece.

`harness bench halves NAME` compares objections for 100 answers, tokens for a finished piece, and pieces that came back with a
"no". What one person writes in one thread hangs together, so whole threads are drawn for the interval. With fewer than six on a side there is none: with
three it was wrong in 19 of 100 cases. Beside it stands whether another lot of the threads would have set the two as far apart in fewer than 1 of 40 cases.
`--since DAY` says when the part was switched on. The reader and the packet were tried like this until 27 December 2026. They are on for
everybody now, so the command refuses their names.

**How many answers that takes** was tried with parts that never existed, so the true difference was nothing:

| Answers of the person | Threads | So far from nothing the interval still reaches, objections for 100 answers |
| --- | --- | --- |
| 200 | 8 | 35, and in every third case there are too few threads |
| 500 | 21 | 22 |
| 1,654 | 43 | 10 |

A person writes almost only in one thread of a project, so few threads carry nearly all answers. A part that shows in what an
agent does right afterwards should count that as well. It says more, and sooner. In 150 such trials the interval was wrong 9
times, as it should be.

## Where it lies

In `bench/` of the harness's state folder, for the owner's eyes only, 60 days long. It holds what a person typed. Known passwords
are taken out before anything is kept, and what the owner has had forgotten goes here too. Nothing of it belongs into a
repository, a ticket, a commit or a log.

## What it can't tell

- Only what was recorded on this machine, and of agents other than Claude and Codex only what they did in T3.
- A machine without Claude can't sort or judge: `label` and `try` then say "no program", and nothing counts as "no objection".
- One company's model sorts and judges. `check-the-judge` shows how far another one agrees.
- An objection that came for another reason in the next hour counts against or for a point all the same.
