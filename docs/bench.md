# The bench: a change is tried on real work first

Nobody has to believe an agent who says that the harness has got better. `harness bench` runs a part on moments that really
happened, in projects it wasn't made for, and looks at what the person wrote next.

```sh
harness bench collect                               # moments from what Claude and Codex have recorded on this machine
harness bench label                                 # what the person's next words mean, once for each moment
harness bench try my_part.py:look --at end          # a new part against saying nothing
harness bench try my_part.py:look --old old.py:look # new against old, on the same moments
harness bench try my_part.py:look --second          # the sample that is kept apart
harness bench check-the-judge                       # another company's model judges 40 again
harness bench halves NAME                           # threads with a part against threads without it
```

Each of them takes `--json`.

## A moment

A person had asked for something, an agent worked on it for at least 12 steps, and then the person wrote again. Its form stands in
[the plan](plan.md#a-moment).

- **What the person typed** comes from the list that the harness keeps anyway (`shared_words`), never from the recording: there
  a lead's message to a helper looks the same. So conversations in which no person has typed anything are not read.
- **Which conversation belongs to which thread** T3 says. When a thread gets a new conversation, T3 forgets the old one. Then the
  same words at the same time show it. The same words alone don't: leads hand them on to helpers.
- **`ended`** is true only if the agent's turn was over with that message and nothing came after it. Claude says so with
  `stop_reason`, Codex with `task_complete`.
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
  them, never two from the same two hours of a thread.
- **Two samples:** each two hours of a thread belong to one of them for good. Whoever works on a part uses the first one as often
  as they like. The second (`--second`) shows a part a moment only once. A change counts when both say the same.
- **Was a point worth it?** A model looks at the person's next six messages: did they come back to that very thing themselves
  (`again`, or `go` for a permission), did they not (`no`), or was the point wrong (`off`)? It has to copy the words that say so,
  and the program looks whether they stand there. It doesn't know which side a point is from.
- **`no` doesn't mean useless.** The person may simply not have asked again. So the share is a lower bound, and good for comparing.
- **By kind:** if the points have a `kind`, the answer says for each kind how many were worth it.
- **Better or worse:** a point to which the person came back counts one, any other one minus one. So a part has to be right more
  often than not. Each number has the interval in which it lies in 95 of 100 cases. If that holds zero, or old and new differ in
  fewer than 6 moments, the answer is "can't be told".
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

Recordings can only try what reads or speaks once. What changes how agents work is on for every second thread:

```python
from harness_core import halves

# The same answer on every machine, for as long as the thread lives.
halves.with_it("reader", thread_id)
```

This is the only place that decides it. Each part divides anew, or the threads with one part would have all the others too. A part
that counts pieces instead of threads gives the ID of the piece.

`harness bench halves NAME` compares objections for 100 answers, tokens for a finished piece, and pieces that came back with a
"no". What one person writes in one thread hangs together, so whole threads are drawn for the interval. With fewer than three on a
side it says so. Since when a part is on, the parts that keep rows of their own say themselves (`_OWN` in `bench/compare.py`). For
others: `--since DAY`.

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

- Only what was recorded on this machine.
- One company's model sorts and judges. `check-the-judge` shows how far another one agrees.
- An objection that came for another reason in the next hour counts against or for a point all the same.
