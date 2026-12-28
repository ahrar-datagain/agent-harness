# The plan: a harness that fits any project and looks after itself

This page is enough to build from. You need no conversation and no memory for it.

- **Take a piece:** each one below has a ticket. `harness work start --ticket KEY` binds it to you.
- **State stands in the tickets,** never here. This page says what, why, where and how we see that it helps.
- **What you learn goes in here in the same hour,** under [Learned while building](#learned-while-building), before you go on. When it
  changes a number or a decision, change that line too. What only stands in a conversation is gone after the next summary.

## What the harness is for

A person says in a few words what they want. Agents build it, in any project, with any provider, on any machine. The harness
does only what a single agent can't do for itself:

1. see that the work is still what the person asked for,
2. keep agents out of each other's way and carry results between them,
3. bring finished work to where people use it,
4. find out whether the harness itself helps, and change or drop what doesn't.

## Five questions for every part

A part stays only if all five have an answer. A new one isn't merged without them.

1. **Does it work unchanged in any project?** What would change with the project belongs into the project's own files.
2. **What does the person notice of it?** "Safer" and "tidier" are no answers.
3. **Which number shows that it helps,** and what was that number before?
4. **What does it cost** in tokens, words put into conversations, and seconds?
5. **When does it go again?**

## What we know

### From others

| Finding | Source |
| --- | --- |
| In 20,574 real sessions, 38 % of the mistakes went against something the person had said, 27 % were misreadings, 23 % wrong reports. Agents noticed 3 % themselves | [How Coding Agents Fail Their Users](https://arxiv.org/abs/2605.29442) |
| A second reader beside the agent brought 9 of 10 back. People stepped in 4 % less, tokens fell by 5 % | [Wink, in use at Meta](https://arxiv.org/abs/2602.17037) |
| The best check for its price: one fresh reader who sees the request and the result, not the agent's story. +4 to 9 points for 0 to 25 % more. An agent checking itself costs more and brings less | [Rethinking Verification](https://arxiv.org/abs/2610.34577) |
| 7,092 runs: the harness hardly changes the result, but the cost by up to 5 times. One with four tools is among the best | [HarnessTax](https://arxiv.org/abs/2612.05657) |
| 35 versions of harnesses with the same model: no better results, nearly twice the tokens | [Don't Blame the LLM](https://arxiv.org/abs/2607.03691) |
| 97 % of all tokens are the same conversation, read again at each step | [12,000 real sessions](https://arxiv.org/abs/2612.11778) |
| In a start stand only the tools that many conversations use, the others come when they are asked for: 60 % less text of tools, tried on real users, as good as before. Most tools were needed in fewer than 20 % of the conversations | [Cursor](https://cursor.com/blog/improved-token-efficiency) |
| Too many tools cost up to 4 times the tokens and hardly change the result | [Route, Don't Overload](https://neurips.cc/virtual/2026/169814) |
| A warning: fewer tokens are not always less cost, because an agent that misses something goes another way | [Token Reduction Is Not Cost Reduction](https://arxiv.org/abs/2607.12161) |
| Parallel helpers bring 1 to 5 points for up to 3.8 times the cost. A conversation begun anew gets on faster than one that goes on | [Parallel subagents](https://arxiv.org/abs/2611.33893) |
| Rule files triple in size, because nobody knows any more why a rule is there. With the reason beside each rule that stops | [1,867 repositories](https://arxiv.org/abs/2608.11095) |
| A harness improved on one set of tasks gets worse on others. Keep a change only if it helps on tasks it wasn't made from | [TransHarness](https://arxiv.org/abs/2611.33757) |
| A loop that collects failures, proposes small changes and keeps only what passes a comparison improved the harness in all nine trials, on unseen tasks too | [Self-Harness](https://arxiv.org/abs/2606.09498) |
| 56 % of first messages leave something out, and half of that could be found in the project | [Instructions Are Evidence](https://arxiv.org/abs/2610.17757) |
| 732 runs with a rule that was no longer true: agents followed it, worked around it, and never repaired the file. To correct such a line helps more than to delete it | [When Instruction Files Go Stale](https://arxiv.org/abs/2611.09802) |
| A note that is linked to what it came from is checked before it's followed. Without that link more notes do harm | [Evidence-Linked Memory](https://arxiv.org/abs/2611.14320) |
| 500,000 developers: agents bring 240 % more commits, but only 30 % more releases. The rest waits behind people | [Writing Code vs. Shipping Code](https://www.nber.org/papers/w35275) |
| Claude Code with a map of the repository that it can ask: as many tasks solved as without, 17 to 26 % fewer tokens for repairs, 25 to 39 % fewer for finding a fault and more faults found. More tokens for writing tests. Tried with a small model | [How Should Agents See Code?](https://arxiv.org/abs/2611.07286) |
| Another map in the same agent with a larger model: 8 to 12 % dearer, no better. Asking a language server: 19 % more tokens. So it depends on the form, and has to be tried here | [Cost-Inefficient Behaviors](https://arxiv.org/abs/2609.30725), [Does a Language Server Save Tokens?](https://arxiv.org/abs/2608.13568) |
| Two thirds of all tokens come after the first edit, for reading again, looking at differences and testing. An agent that first says what will change, and stops when a program has seen exactly that change, needs 24 to 54 % less | [FlowPlan](https://arxiv.org/abs/2611.13241) |
| 41,090 paths named in 3,602 files for agents: 5 % lead nowhere. Of 184 rules about what may use what, 18 % were broken on the day they were written, and stayed so | [Does the Agent's Map Match the Territory?](https://arxiv.org/abs/2611.29916) |
| Old and new version run side by side, and a model that knows the wish says which difference was meant: 24 real faults in 400 changes, 62 % of its warnings right, 9 minutes each | [PatchGuru](https://arxiv.org/abs/2602.05270), after [Testora](https://arxiv.org/abs/2503.18597) |

### Measured here, on 27 December 2026

From recorded sessions of five projects: 432 times a person wrote again after an agent had worked.

- **In 94 of them (22 %) the person said that the agent had gone wrong.** 60 more objected to something else. By project it was
  between 11 and 28 %.
- **About what:** an earlier word ignored 25, misread 23, waits or asks although it could go on 22, did what nobody asked for
  13, right goal but wrong way 11.
- **A reader of the steps is worth nothing.** It got the person's words and a list of all steps. The small model raised the
  alarm in 22 of 40 cases with an objection and in 22 of 45 without. The middle one hardly ever did, in 0 of 40 and 2 of 45. More
  facts and a better order of questions didn't help. Don't build it again.
- **A reader of the last message works.** It compares the message with the person's words and raises one point at most, with an
  exact copy of the words it rests on. It needs nothing else: the steps and older words on the subject brought nothing.
- **Tried where a turn had really ended:** 161 of the 432 moments. The stricter question speaks up in 25 of 83. In 12 of these
  the person had to come back to that very point themselves, and none was wrong. Typical ones: "I'm ready to install as soon as
  you say yes", "I'm aiming to switch it on tonight", after the person had asked for it at once. The cheaper model is as good as the
  large one.
- **71 of the 94 objections came while the agent was still at work.** For its messages in between another question works, but
  seldom: it spoke up in 6 of 50 cases with an objection and in 1 of 50 without.

| Reader, thinking low | Tried on | Tokens in | Spoke in | The person came back to it | Wrong |
| --- | --- | --- | --- | --- | --- |
| Words, message, steps, older words, Opus 5.6 | 95 moments, turns not always ended | 4,700 | 69 | 39 of 93 points | 4 |
| Words and message, Opus 5.6 | the same | 2,370 | 78 | 44 of 109 | 5 |
| Words and message, one point, Opus 5.6 | 96 new ones | 2,170 | 76 | 38 of 76 | 4 |
| Words and message, one point, Sonnet 5.6 | the same 96 | 2,170 | 63 | 32 of 63 | 3 |
| The same, Sonnet 5.6 | 83 real ends | 2,470 | 40 | 15 of 40 | 0 |
| **The stricter question, Sonnet 5.6** | the same 83 | 2,500 | 25 | 12 of 25 | 0 |
| **The finished one: the same, and what is less than 60 % sure is dropped** | the same 83 | 2,230 | 14 | 10 of 14 | 0 |
| The finished one | 144 real ends, these 83 among them | 2,170 | 25 | 15 of 25 | 0 |
| The finished one, only where an agent waits | the same 144 | 2,170 | 15 | 10 of 15 | 0 |
| **The same on the bench, with its stricter judge** | 192 real ends, both samples | 2,650 | 16 | 7 of 16 | 1 |
| The same on moments that no trial had seen | 51 real ends | 2,508 | 1 | 0 of 1 | 0 |

How far to trust this: the bench has judged the last form again and more strictly, and found a third of its points worth it
instead of half ([piece 1](#1-the-bench-every-change-is-tried-on-real-work-first)). One company's model sorted the 432 answers and
judged whether the person came back to a point. Another company's model judged 40 of the points again without knowing that, and
said the same for 35. It found the person coming back in 16 of 40 instead of 21, and three points where it had been good that the
agent waited. The lead read 34 points by hand and found about three of four right. What counts in the end are the numbers of piece
3 in real use.

From ten finished pieces of one project, followed from the wish to the end:

- In 51 % of the time nobody worked on the piece. Finished work waited 55 of 112 hours for a big release, although a release takes
  20 minutes with 1 change or 200.
- 76 % of the tokens came after "it's finished". Repairs made 93 of 273 faults. After the second "no" it was cheaper to cut.
- An agent reads about 380,000 tokens for one step.

From the harness itself and the providers' records:

- On one day we put about 5 million words into conversations on two machines, half of them one list that changed nothing.
  11,000 lines had no user.
- Conversations that are read again at full price are 7 % of Claude's cost on one machine: after a summary 2.6, after more than an
  hour of rest 1.8, after a change of account or model 2.3. So this is no piece of its own.
- **Length is the bill.** On one day Claude's agents on one machine took 38,566 steps and read 401,000 tokens for each. 69 % of the
  steps read more than 300,000. A conversation grows by 4,400 tokens a step: about half is what tools return, 30 % what the agent
  itself writes and thinks, a tenth comes from us.
- **What stands there before the order** is a tenth of that: in T3 a helper began with 47,000 to 70,000 tokens, the same kind of work with Codex with
  20,000 to 23,000. Three of Claude's own tools were 11,000 of it, and nobody called one of them in 310,094 steps. They are out since 27 December
  ([the count](listener.md#what-a-conversation-begins-with)).

## What the person asked for, and where it is

Every wish that is still open has a line here. A new one gets its line in the same hour. If it fits no piece, that is said to the
person, with the reason.

| Asked for | Said on | Where |
| --- | --- | --- |
| Somebody notices before I do that an agent waits, asks or goes wrong | 26, 27 Dec | 2 |
| Show the main ways, from import to export and settings, instead of a pile of tests | 25, 26, 27 Dec | 8: `harness ways` is there, 7 calls it. Our own 1,311 tests are gone since 27 Dec |
| It fits any project, and uses what one project taught for all | 27 Dec | the five questions, 5, 7 |
| It looks after itself without eating the tokens | 26 Dec | 3, 4, 6, 9 |
| Maps and graphs that draw themselves, for each repository, for agents and for people | 21, 22, 23, 26 Dec | 10 |
| Better code reading than searching everywhere. A few searches read whole disks | 26 Dec | 10 |
| Every rule and every version on all machines, not on some | 24, 26 Dec | 5; versions go out like that already |
| What is finished is on, for everybody, without a switch | 24, 25 Dec | 7 |
| Tickets, documents and board slimmer and connected | 25, 26 Dec | 6 hands them over, 7 closes them, LEAN takes out what nobody uses (4) |
| Colophon is where all of this is seen and steered, and we go on building it | 16 to 18, 25, 26, 27 Dec | 11 |
| A ticket in work shows what is going on: words, steps, pages, walks | 18 Dec | 11 |
| Plans and documents are pages in Colophon, with pictures, and never out of date | 18, 21, 25, 26 Dec | 11 |
| A ticket starts an agent by itself | 22 Dec | 11: [how it works](ticket-starts.md) |
| The steps of a piece stand in its ticket, and one sees what is still missing | 27 Dec | 11 fills them from what agents do |
| Colophon's versions go live from our own server, without GitHub and without a hand | 27 Dec | HARNESS-33, the first ticket that has started its own agent |
| Milestones, to-dos and deadlines can be seen | 18 Dec | Colophon has them. 11 fills them |
| Walks with video, notes of agents on every machine, old versions deleted | 16, 23, 26 Dec | work in Colophon, stay |
| Every problem in one list, each with an honest answer, and it gets shorter by itself | 26 Dec | 3 counts them, 9 works on the largest group |
| Whoever researches hands over the sources, not a summary of summaries | 26 Dec | 6: the packet names them |
| How long a screen takes to answer, measured on the way | 26 Dec | 8: each way notes its seconds, old beside new |
| Old faults in groups, one agent for each group, from the board | 26 Dec | works, stays: a known fault is [a line in its ticket](readings.md#known-faults) and nowhere else |
| One vault for all machines and providers | 25 Dec | works, stays |
| Stopped means stopped | 26 Dec | works, stays |
| One look says which machine is empty, partly used or full, with memory, processor, disk space and how busy the disk is | 27 Dec | 12 |
| Lead, captain, writer: somebody who only decides and hands out, somebody for each subject, somebody for each piece | 27 Dec | 13. We work like that since 27 Dec |
| No sentence that stands in every message to an agent | 27 Dec | gone from the rules the same day, and from the program with 9 |
| All of this for every project that is there, not for the harness alone | 21, 22, 27 Dec | 10 and 11: the picture of the program comes by itself in every project |

## The pieces

Where each piece stands is in its ticket, not here. 9 needs 1 to 3, and 11 needs what 6 finds out about which ticket a thread works on. The exact forms that several pieces share
stand [at the end](#exact-forms).

### 1. The bench: every change is tried on real work first

**For what:** nobody can say today whether a change of the harness helps. With this, each one is tried on moments that really
happened, in projects it wasn't made for, before anybody gets it.

**What is there:** `harness bench` ([bench.md](bench.md)), with five calls.

- `collect` makes moments from the recorded conversations on this machine, of all projects, of Claude and of Codex. A moment is:
  what the person had said until then, the agent's steps since (one line each), the agent's last message, whether its turn had
  ended with it, and what the person wrote next. After the first run only what is new is read.
- `label` has a strong model say once for each moment what the next words mean: the course was wrong, something else was wrong, or
  no objection. Ten moments go into one question. That takes half the tokens of the first trial, and tells an objection from the
  rest as before in 95 to 97 of 100.
- `try PART` runs a part on the same moments, old against new: at least 90, from at least three projects, half of them with an
  objection where there are so many, never two from the same two hours of a thread. In the result each counts as often as such moments really
  come, and a thread is one case. It prints for each project what was raised, what the person came back to, what was wrong, tokens and seconds, each share with
  how sure it is. A second sample that no trial has seen yet, under whatever name, confirms it.
- `check-the-judge` and `halves NAME`, see below.

**What recordings can't tell:** they only try what reads or speaks once, such as a reader, a hint or the moment for a text. What
changes how agents work, such as a packet, is on for everybody as soon as it is finished, and the week before is held against the last week
since. A text of ours of which nobody knows whether it is any good goes to every second thread (`halves.with_it`, the only place that
decides it), and `harness bench halves NAME` compares the two halves.
Objections alone need many answers: with 200 of them only a difference of about 35 in 100 is certain, with 1,650 one of 10. So a
part also counts what the agent does right after it.

**The rule for keeping a change:** better for certain over all projects together, a gain in at least two of them, worse for
certain in none, and never judged on the project it came from. With 96 moments hardly any project alone can show a gain for
certain.

**The judge is checked too:** another company's model judges 40 again without knowing the first answers. If the two agree in fewer
than 8 of 10, the question for the judge is wrong, not the part. That happened at once: with the question of the first trial it
was 29 of 40, and our judge saw the person come back twice as often as the other one. It had let words on a related matter pass.
Now it has to copy the person's words about that very thing, and the program checks the copy. With that it was 39 of 40, on cases
of the other sample. The sorting was the same in 34 of 40. All five differences about an objection go one way, so our shares are
good for comparing but rather too high.

**The reader of piece 2, tried with it** on 189 moments at real ends of turns, from 8 projects, in two separate samples. 45 of
them were in the first trial too. Sonnet 5.6, thinking low, judged by the stricter question:

| Reader | Spoke in | The person came back to it | Wrong |
| --- | --- | --- | --- |
| The question before it | 83 of 189 | 24 of 83 (20 to 39 %) | 2 |
| **The stricter question** | 54 of 189 | 18 of 54 (22 to 47 %) | 2 |
| of these: the agent **waits** | 26 | 13 of 26 (32 to 68 %) | 1 |
| of these: something is **open** | 28 | 5 of 28 (8 to 36 %) | 1 |

So a point is worth it in one of three cases, not in one of two as the first trial said. **Points of the kind "wait" are worth it
in half, those of the kind "open" in a fifth.** That was so in both samples and with both questions. How sure the model says it is
(`sure`) tells nothing: from 60 on it was right in 9 of 29, below in 9 of 25.

**The same answers counted anew** on 27 December, 04:50 UTC, each as often as such ends really come (16 of 100 have an objection) and a thread as one case. The gain is for 100 ends of a turn:

| Reader | Against | Points worth it | Gain | In |
| --- | --- | --- | --- | --- |
| The stricter question | the one before it | 34 of 100 | +10 (4 to 18), **better** | 14 threads |
| of these: **waits** | silence | 50 of 100 | 0 (-6 to 8), can't be told | 14 |
| of these: **open** | silence | 19 of 100 | -9 (-13 to -5), **worse** | 10 |
| The finished reader | silence | 44 of 100 | -1 (-6 to 2), can't be told | 7 |
| The finished reader, on 51 moments nobody had seen | silence | 0 of 1 | can't be told | 1 |

What stands and what doesn't: that the agent hears only where it waits **stands**, and more firmly than before. That the reader is **not proven** stands. That it had been confirmed "in both samples"
**doesn't**: its second sample was the one that the form before it had been tried on 13 minutes earlier, only under another name. The bench
gives no reason to put it on for all. It's on for all since 27 December because the person wants what is finished to be used, and [a number says when it goes](#2-the-reader-at-the-end-of-a-turn).

**Where:** `harness_core/bench/` and `harness_cli/bench.py`. What the person typed comes from `shared_words.py`, which already knows
it for all machines. Moments stay in the private state folder with owner-only rights. They never go into a repository, a ticket or
a page.

**How we see that it helps:** no part goes out any more without a line that says what it did on the bench.

**When it goes:** when providers offer the same for a person's own sessions.

### 2. The reader at the end of a turn

**For what:** the person no longer has to say "do it", "you didn't answer me" or "I told you before". Somebody notices it first.

**What is there:** when an agent ends its turn in a thread to which a person has written in the last 24 hours, a fresh model
reads the message. How it works and what it costs so far: [reader.md](reader.md).

- *It gets* the person's last ten words, numbered, at most 9,000 characters: typed, chosen on a card or refused. And the agent's message.
- *It names one point at most,* the one the person would have to write back about: the agent **waits** for or asks about something it
  could do itself now, or something is **open** that was asked for and isn't dealt with. The question stands under
  [exact forms](#the-question-of-the-reader).
- *The program checks it:* the words must stand in exactly the one that it names, and count only as a whole sentence. It drops a no, what
  the person has changed later, what is less than 45 % sure, and what came after somebody had written again. A second look then only
  searches for what speaks against the point. A thread that got a line gets no other one until the person says something new.
- *Not asked at all* where the turn waits for a card, an approval or its own command, or ended at a limit.
- *Only where the agent waits does it hear of it.* What was left open is noted in the row and nobody is told: see what it really costs.
- *The agent gets one line and goes on:* it quotes the person's words with day and time and those of the message. "If that is yours to do
  now, do it. If not, say in one sentence why." It says that it is no new permission.

**How it reaches the agent:** in Claude as the answer to `Stop`, which may wait up to 20 seconds. The person sees nothing of it. In Codex
a person has approved five seconds for that entry, and that must not change, or the approval is gone. So there, and in Antigravity, the
turn ends, and the line comes as a message a few seconds later, which the person does see. No answer, no room, offline: nothing happens.

**Which model:** the cheapest one that is as good on the bench as the best, today Sonnet 5.6 with low thinking. Another company's
model than the agent's, once one has been as good on the bench.

**What it really costs:** about 2,400 tokens and 2.5 seconds for a reading, the second look included, and one more step of the agent where
it gets a line. A fifth to a quarter of the ends are left alone before any model is asked.

**What it is worth:** tried on 1,354 real ends of 24 to 27 December, of all three providers and ten projects, each with the old and with the
new version. A strong model judged every line without knowing which version it was from. The last 420 ends were only looked at when the
version was finished:

| | Lines | Right | Wrong |
| --- | --- | --- | --- |
| Before, all 1,354 | 34 | 21 | 13 |
| **Now, all 1,354** | 16 | 15 | 1 |
| Before, the last 420 | 7 | 4 | 3 |
| **Now, the last 420** | 3 | 3 | 0 |

The one wrong line waited for a command that ran in the background. The recording doesn't say so, and in real use the provider does. Of 13
made-up reversals the old version went against three, each time: an answer on a card and two refusals, which it never saw. The new one went
against none in three rounds. What it costs is six right lines: a wrong one weighs more than ten of those. By the first trial the person
came back to 13 of 26 points where an agent waited, and only to 5 of 28 where something was left open. That is why the agent hears only of
the first kind.

The form before this one is **not proven** by the bench, neither for nor against ([counted anew](#1-the-bench-every-change-is-tried-on-real-work-first)):
1 to 2 of 7 on the first sample, 5 of 9 on the second, which wasn't unseen any more, and 0 of 1 on 51 fresh ones. This one hasn't been on the bench
yet. So what agents do with its points in real use decides.

After that trial one sentence came in: whether something is right as it is shown stays with the person. With it the 39 ends that had got a
line from either version were asked again, three times each, and no question about a picture or a design got one any more. An answer isn't
the same each time: 9 of the 39 went one way and the other.

**Where:** `harness_core/reader.py`, asked by the listener on `Stop` ([listener.md](listener.md#what-is-asked-when)). It asks the model
through `ask.py`, which any part can use for one closed question. What the person typed: `words.TYPED`. Each reading is one row with its
cost, for pieces 1 and 3. `harness reader` shows them.

**On for all** since 27 December 2026, in every thread on every machine. Until then it was every second one: in the first eight hours on the
machine with the most threads 38 ends fell into the half without it, 2 of the other 3 had something running in the background, and one was
read. With so few, 200 answers would never have come together.

**How we see that it helps:** `harness reader` says how many of its points led to work, and how often a person objected in the week before
that day and in the last week since. The second number can't say which change of that day it was, so the first one decides.

**When it goes:** if on 26 January 2027, after 30 days, fewer than half of its points have led to work, or a person objects more often than in
the week before and that is more than chance. Half, because on the bench the person came back to 13 of 26 points of this kind: below that it says
less than it did there. It takes 20 points on all machines together, so ask `harness reader` on each on which people write to agents. By the last trial (16 lines in four days) there should be about 120. If really only three of ten were
any good, 20 would still look like half in one of 20 cases. If nine of ten are, fewer than half practically never comes by chance.

**Next, once this has shown that it helps:** the messages in between, with the question that was tried for them. Its line comes with the
agent's next step, so nobody waits for it.

**Not part of it:** no reading of steps (tried, see above), no blocking of tools, no report to the person.

### 3. Four numbers for each project

**For what:** the person sees in one line whether it's getting better, and we stop guessing.

**Each machine [counts four things](numbers.md) at night.**

1. of 100 answers of the person, how many say that the agent went wrong (the labels of piece 1),
2. tokens of everybody in the project for a change that went out,
3. median hours from writing a change to its appearance on the published main line,
4. of 100 changes that went out, how many a small later one mended within two days. About half of them had a real fault. This one needs no model and no person, and it
   doesn't depend on how often somebody pushes.

For each project over all machines, this week against the week before, and "better" or "worse" only if it's more than chance. If a number is worse
on two days in a row than in the two weeks before, by more than chance, and a version went out, the lead gets one line with the version, what
was in it and three examples. "A fifth worse" was the first rule. With real days in random order it rang in 33 of 100 nights, this one in about 5.
`harness numbers` shows the comparison. Use `harness numbers why` to investigate a warning.

**[Ticket deliveries](numbers.md#verified-ticket-deliveries)** appear alongside the four. Use `harness numbers --project NAME --json` to check dates,
gaps and whether the two weeks can be compared. Each ticket counts once per step, in the week it reached that step.

- **Accepted** means checks and independent review passed for the full scope on the same revisions. Without mapped tests, all declared
  [ways](ways.md) must also pass on that revision. The person's own acceptance remains unknown.
- **Verified live** adds a successful live check for every required revision. Delivery time runs from the recorded start of work until both steps are complete.
  A [rollback](live.md) counts separately and can change an earlier week. Check `harness live` for what runs now.
- **Unknown** (`?` or `null`) is never zero. A live revision with no accepted match earns no credit and leaves the week's total unknown.
  Report how many were observed and what is missing.
- **Tokens per delivery** divides all project tokens in seven finished UTC days, including failed, open and abandoned work, by verified deliveries.
  Cost is unknown if that count is zero or unknown, or usage is incomplete. With a known positive count, partial usage gives only a lower bound.

**Where:** `harness_core/numbers/`. Tokens come from T3's own count for each turn, changes from Git's log of the main line, labels from
piece 1. The exchange between the machines takes the sums along.

**How we see that it helps:** a change that made things worse is found within two days, not by the person.

**When it goes:** never as a whole. A number nobody has acted on in 60 days goes.

### 4. Less text from us

**For what:** agents read what they need for the work, not us. Fewer tokens at every single step.

**What gets built:** nothing is said twice in a conversation. The list of migration numbers comes at the start and when somebody touches
a migration, not at each step. The clock only when five minutes have passed. The brief after a break says only what is new. Texts
that changed nothing go: "possible loop", "goes on without you", "context is about N tokens". Parts without a user go.

**The measure from then on:** a budget of words for one conversation and day. `harness listener` shows it. A new text needs its place
in the budget, and takes it from another one.

**How we see that it helps:** from about 5 million words a day on two machines to at most 1.5 million, with the same share of agents
who do what a text is about.

**When it goes:** each text for itself, when the next step after it is the same with and without it.

### 5. Every rule with its reason, and each in its place

**For what:** rules stop piling up and contradicting each other. Agents on every machine and of every provider work by the same ones, only
by those that are still true, and read fewer words of them at every step.

**What is there** ([how it works](shared-rules.md)):

- *One source* for the general rules, private and on one machine. Under each rule stands, for people and programs only: why, whose word it
  was and when, by what one sees that it's kept, and until when. A program writes each provider's file from it, without these notes, for
  all machines, within a minute after a change. A machine that didn't get it is named.
- *A person changes a rule by saying it.* `harness rules say` puts their words in the right place, replaces the rule that they supersede, and
  shows both. Only their own typed words replace a rule of theirs.
- *Each night* the program looks through the rules: one that names a program or file that is gone, one whose last day has passed, one about
  a single project, the same one twice, and after a change two that say opposite things. If only a name has changed, it corrects the
  line. A rule that isn't the person's word goes into an archive if a program can prove one of these, with one line to the lead, and one command
  brings it back. What only a model claims is named and nothing more, and so is a rule that the person gave themselves: their word ends with
  their word. No agent does this on the way, because none ever has.
- What only whoever leads needs stands in a file of its own. The harness says it to them at the beginning and after each summary, and
  nobody else reads it.

**What is left:** the same question for the parts of the harness: would it change with the project? Then it reads that from the project, and
does nothing where there is nothing. Migration numbers, for instance, only where a project has migrations.

**Where:** `rules_source.py`, `rules_lead.py`, `rules_look.py`, `rules_bring.py` and `rules.py`. For parts: their own module.

**How we see that it helps:** no machine with older rules than the others, where four of nine once had them for three days; no project's name
in the general rules; fewer lines after 30 days than today; no more objections of the kind "an earlier word ignored" than before.

**When it goes:** when providers keep the reason with a rule themselves, and share rules between machines.

### 6. Work begins with a small conversation

**For what:** the largest part of all tokens. Reading 400,000 tokens for one step is the bill.

**What gets built:** at two moments the harness begins the conversation of a helper anew, in the same thread, and hands over
[a packet](#the-packet-for-a-new-piece):

- when a lead gives a new piece to an agent that already has a long conversation,
- when a reader's findings come back after a hand-in. 76 % of the tokens lie after the hand-in, and beginning anew took 3 % of the
  steps at most.

Nobody has to order it, and no rule mentions it. After a piece is live, its conversation is closed.

**Never:** in a thread to which a person writes themselves, in the middle of a piece, or by taking something out of a running
conversation. The limits for summing up stay as the person has set them.

**Where:** T3 can begin anew in the same thread (`freshContext` when a message is sent). The packet has
what the new conversation can't know. The place where orders pass is the one that already adds lessons to an order.

**How we see that it helps:** tokens for one finished piece fall, and not more pieces come back with a "no". Worked out from ten pieces,
one conversation for each piece saves 25 % at most. That assumes that no step more is needed, and of two pieces that were done both
ways one needed more. **Every piece begins like this** since 27 December 2026. `harness compact packets` holds what a piece begins with, and what a finished one
took, against the pieces from before.

**Since 27 December 2026** it is built as [compact.md](compact.md#a-piece-begins-with-a-small-conversation) says. Three packets made by
hand from real pieces had shown what was missing: the helper's own half of the exchange, open changes, the last checks word for word, and
the folder in which it really worked. It also works if the two sit on two machines: of 801 messages in a week that gave a piece or findings to a
helper that had handed in, 231 came from another one, into conversations of 328,000 tokens (a piece) and 487,000 (findings) in the middle.

**When it goes:** if on 26 January 2027, after 30 days, a finished piece in the middle takes no fewer tokens than the ones before did, or comes back
more often. Only five pieces are left from before, all from one project. So the tokens for a change that went out (`harness numbers`) have to say the same.

### 7. Finished means live

**For what:** a wish of the person is in use hours earlier, and a version that breaks something is gone before they meet it. Finished work
waited longer than it took to make.

**What gets built:** each project says in [its settings file](#the-file-of-a-project) how it goes live, how one sees what is live, how to go
back, and who has to say yes: nobody, the lead or the person. As soon as a piece has the reader's yes and its checks, the harness calls
that command with whatever is ready. "Out" is only what is seen running, and what is worse goes back by itself, except over stored data. [How it
works](live.md). There are no fixed hours and no collecting. Where a person has to decide, they get one question, once. The harness builds no
release tool of its own: it calls the project's.

After the second "no" for a piece the lead hears which commits could go live as they are: those that no finding is about and that share no
file with the others. The rest becomes a new piece. After the yes nothing is added to a piece.

**What others do:** [Google](https://sre.google/workbook/canarying-releases/) compares old and new at the same time, by few signs and one version at a
time. In [Spinnaker](https://spinnaker.io/docs/guides/user/canary/judge/) one critical sign decides alone. [Argo Rollouts](https://argo-rollouts.readthedocs.io/en/stable/features/analysis/)
takes back what failed and leaves what nobody can judge to a person. With [deploy-rs](https://github.com/serokell/deploy-rs) the machine goes back by itself,
also if the sender is gone. We took these four. Left out: a share of the visitors for the new version, scores and statistics, because they need thousands of
requests, and any new service.

**Tried:** of 13 versions of the harness that had broken something in seven days, four would have gone back or been said within a minute, one after half an
hour, two more probably, and six not. Of twelve harmless ones none. Going back takes four seconds. A version nobody would notice (documents, tests) is installed nowhere.

**How we see that it helps:** hours between the yes and live fall below 1. In the six pieces that were followed to the end it was 9 on
average. And how many versions that broke something were met by an agent or a person.

**When it goes:** if a project's own pipeline does it.

### 8. The main ways keep working: old beside new

**For what:** what people do with the product every day still works tomorrow, from beginning to end, without a collection of tests that has
to be kept, run and repaired.

**What is there:** `harness ways` ([ways.md](ways.md)). A project names three to twenty main ways in its file, for example "from import to
export" or "change a setting and see it work". Each is one command that goes the whole way on a running program and leaves what came out
in a folder: files, answers, the text of a screen. **It holds no expected values.** Before a release the harness lays out two copies of
the program, one from the commit that is live and one from the new one, each with data of its own, never the live system itself. It
goes every way twice on the old one and once on the new one. What differs between the first two, such as times and new numbers, doesn't
count, at exactly that place. What else differs has to come a second time. Then a model gets it with the words of the wish and says
whether it was meant, and the program looks whether the words it names are there. If nothing differs, no model is asked.

- *It is all we have ourselves.* The harness has [no tests to keep](release-check.md#no-tests-to-keep) since 27 December, only its main ways in `ways/`.
- *It keeps itself up to date,* because the live version says what is right. A way has to be changed only when the way itself changes.
- *It sees what got slower:* each way notes its seconds. More than half as long again, and more than a second, counts as a difference.
- *It fits any project:* a command line program, a library with a small example, a service, an app that a program walks through.
- *The harness proposes the first ways:* `harness ways` names the project's own commands that agents ran most often, out of what the
  bench has recorded. An agent of the project makes the ways.

**How work is proven, in any project:**

1. The agent shows its change once on the running program. A small check it writes for that is thrown away afterwards.
2. One fresh reader sees the request and the change, once, while it goes to the test site.
3. The main ways give the same as before, or the ticket says why not.
4. Nothing else is collected.

**What we know:** in one project old and new got 13,166 recorded requests and 28 real files. 28 of 471 kinds of requests differed, and all 54
files that came out were the same. Of 273 known faults it would have shown 3 for certain and 15 at best. Collecting real requests was
the expensive part and isn't built.

Tried on 27 December in two projects, the harness itself and a web service, on their own history:

- **372 versions, each against the one before it.** 323 came out the same, and no model was asked. 29 were different as asked. 20 cried,
  and in 15 of these nothing was wrong: 4 of 100 versions.
- **Four cries were real, and nobody had written them down:** a step that takes 9 s instead of 4, an answer that lost its content type, a
  ticket that can no longer be finished as before, and a crash.
- **30 faults drawn by lot, from the version before each to the one that brought it: none was shown.** They need a special case: two at the
  same moment, a full disk, a large amount. Of 223 repaired faults 12 change at all what comes out of a way.
- **These 12, put back with the words of another commit beside them: all 12 were shown.**

An outside reader then found that it swallowed some real changes: an amount of seven digits that doubled counted as an ID, a crash that writes
a file with another number in its name each time counted as chance, and of many amounts only the first was shown. Repaired on the same day,
and measured again with what the old and the new comparison say of the same outputs:

- **3,080 faults put into real outputs of 60 versions of both projects:** 1,863 were shown before, all of them now. Of 616 doubled large
  amounts it had shown 17, and of 616 new files with a drawn name none.
- **48 harmless versions, drawn by lot:** a difference in 8 of 248 ways, before and now the same 8. Three versions were different as asked,
  one cried, and one was the same when it was gone again. So false cries haven't become more.
- **The 12 faults, gone again on two machines each:** all 12 were shown.
- **One machine that is only slow no longer makes a change wrong that somebody asked for.** Two have to say the same of the same difference.

The next reader found that the repair hid something new: a word that is there only sometimes and always says "ok" counted as drawn, so
"failed" passed. The cause lay deeper. It asked which words occur at a place, and not which word was seen to vary. Now it goes word by word, and
an ID counts like any other word, because the model can tell a check sum behind a wanted price from a bill that names another client:

- **5,000 invented programs whose chance is known, one fault in each:** of 2,745 that are always there 2,745 are shown (2,281 by the version
  before, 2,173 by the one before that), of 515 that are there only sometimes 506 (406 and 330). Without a fault 1,013 of 5,000 cry (1,101 and
  1,021): these programs are far more restless than real ones, and many of the cries are right, because something new is there twice.
- **24 versions of this project, each against the one before it, on machines with room:** 20 the same, 3 different on one machine alone, 1
  different as asked. None cried.
- **1,272 faults put into what came out of them:** all are shown, 1,254 by the version before, 736 by the one before that. Between neighbours
  without a fault all three see a difference in the same 4 of 56 ways.
- **10 of the 12 faults from above, put back once more:** all 10 were shown. What the other two need, in the second project, was gone.

So it guards what works, for next to nothing, and replaces no reader.

**Where:** `harness_core/ways.py` and `harness ways run`, called by piece 7 before it puts something live.

**How we see that it helps:** in the first two projects it stops at least one fault in a main way that the reader had missed, within 20
releases.

**When it goes:** if it has found nothing in 60 days.

### 9. The harness gets smaller and better by itself

**For what:** it improves without orders from the person, and where it can, by leaving something out.

**What gets built:** a nightly run, small and alone. It makes one proposal, never two:

1. **Leave a text out** that changes nothing. **Built on 27 December:** each text has a name and a purpose, one at a time is left out for
   every second thread, and the ten steps after it decide ([how](listener.md#what-changes-nothing-goes-by-itself)). It looks every hour and not every
   night, because a harm has to end within the hour, and it is gone everywhere without waiting for a version. The version takes out the code.
   Not a number of steps ends it but an interval that is right at every look: the same 200 steps can be one thread. The four numbers of piece 3
   don't decide, because in two weeks no text moves them by more than chance.
   **And what we don't write ourselves:** `harness listener texts` shows with how much a conversation begins, by kind, and says so when it grows. What
   nobody uses there goes out by one row for all machines ([how](everywhere.md#names-in-a-list-of-settings)). Which that is, a person or a lead
   decides, with the count: a tool that is out can no longer show that somebody needs it.
2. **Change a question or a sentence:** from the largest group of objections that occurs in at least two projects. Tried on the bench, on
   projects it doesn't come from, then for every second thread. It goes out by itself only if it makes nothing longer.
3. **Remove a part or add one:** the lead decides, with the numbers of the trial and how sure they are. It never happens by itself. What
   guards against something rare and grave, such as keys that leave the machine, isn't proposed because it was quiet.

**What the person once asked for, and what this piece is for** (19 December 2026, 09:47, chosen from three answers): "Implement the missing Harness
workflows too, including a recurring cleanup responsibility, with no automatic deletions." The old Team had such a duty, with a name and a day, and
nobody ever did it. So nobody is given that duty again: what nobody uses comes up here by itself, with its proof, and a lead decides.
The lead decided so on 27 December, 12:36: the duty gets no successor of its own. **The first round is the piece SMALLER,** ordered the same day: a list of
everything the harness has, with who used it in 14 days, what does it better, and keep, connect or take out. It only reads. The lead reads the list
in the same hour, and nothing goes before their answer. When the next round is due, the lead writes here with that answer.

**The first two, found by hand on 27 December and done the same day:** a known fault is [a line in the ticket of its group](readings.md#known-faults), written by
one program, instead of a copy on each machine (6,855 lines of code became 2,500, and each open fault was found again in a ticket).
The packet for handing over a lead, which no lead had ever saved on three machines, is gone (900 lines and its part of a skill).

What was tried and didn't help is noted, so that nobody tries it again. A version after which a number of piece 3 gets worse by more than
chance goes back by itself.

**Where:** `harness_core/improve.py`, on top of 1 to 3. The way out is the usual one for versions, with all its checks.

**How we see that it helps:** after 60 days the harness has fewer lines and puts fewer words into conversations than today, and no
number is worse.

**When it goes:** if in 60 days nothing it proposed has passed.

### 10. A map of the code that draws itself

**For what:** agents find the right place without reading half the project, and the person sees in one picture what their program
consists of and where work is going on. The person has asked for it four times.

**Tried on 27 December, 02:00 to 02:20:** 24 changes that were really made, eight each from three projects of different kinds. The same agent
got the sentence of the wish and the code as it was before, and named the places that have to change. Once without a map, once with a
map that it could ask, and once with the map's answer to the wish standing in the order from the start.

| All 24 changes | Without | It can ask the map | The answer stands in the order |
| --- | --- | --- | --- |
| Places found | 76 % | 83 % | 82 % |
| Tokens read | 218,000 | 200,000 | **168,000** |
| Steps | 13.4 | 10.5 | 8.9 |
| Seconds | 33 | 28 | 24 |
| Cost | 1 | 0.87 | 0.82 |
| Tokens in each project: web service, app with a database, this one | | 25 % and 18 % fewer, 14 % more | 15, 33 and 11 % fewer |

- **The answer from the start is better than a tool.** 23 % fewer tokens over all (3 to 38 %, so more than chance), and fewer in every project.
  With the tool the 8 % could be chance, and single changes went to more than double.
- Before the trial the rule was 15 % fewer in two of the three projects. The answer from the start reaches 33, 14.7 and 11 %. It's built all the same, because over all it is
  clearly more than chance and costs nothing: no model makes it, in 0.2 seconds, with 3,200 tokens.
- The program alone, without any model, names 72 % of the files and half of the places.
- Finding the places is about a third of a whole piece. So for the piece as a whole this will be less than a tenth, not a quarter.

**The two most used ready-made maps, tried on the same 24 changes** (27 December, 02:45, cut off from the network). Each program got the wish in plain words, without a model:

| | Files named | Places named | Tokens of the answer | Ready after | Size |
| --- | --- | --- | --- | --- | --- |
| **Our own** (`reach.py` and a search over it) | 72 % | 50 % | 3,200 | 4 to 15 s | 15 to 32 MB |
| [CodeGraph](https://github.com/colbymchenry/codegraph) `explore` | 33 % | 14 % | 5,900 | 25 s, the largest project 2 min | 60 to 160 MB |
| CodeGraph `context` | 16 % | 3 % | 1,300 | | |
| [Graphify](https://github.com/Graphify-Labs/graphify) `query` | 38 % | 21 % | 2,400 | 25 to 50 s, the largest project 3 min | 12 to 110 MB |

They answer "who calls this function", and well. A wish names no function. So our own stays, and takes over what others do better:

- *One map for all, a thin layer for each.* One map of the main line that everybody shares, and on top of it only the files that this working copy has
  changed, read at the moment of the question. [ivar](https://dev.to/mnzs/a-code-graph-for-agents-that-spans-repos-and-parallel-features-dme) does that: 18 ms for
  177 changed files. CodeGraph builds one for each working copy, and [its users ask for a shared one](https://github.com/colbymchenry/codegraph/issues/1236).
  Graphify keeps the map [as a file in Git](https://docs.graphify.com/guides/team-workflows) with a merge program of its own.
- *It says that it can't rather than answering from an old map.*
- *Expect little for a whole piece:* the same maker measured 38 % fewer tokens for finding out, and 5 % for a change with its tests.

**The parts of a program, found without a person** (27 December, 02:46): a program grouped the files of three projects by the links between them, and a small model gave each part its name and one
sentence, once. 14, 12 and 10 parts, six seconds and 7,500 tokens a project. Each fits what the project does. From the list of who changes what on which machine it is known in
which part each thread is at work, without asking anybody.

**Using the map**

- *At the start* read the [overview](where.md#everybody-begins-with-the-picture). Use `harness where --parts` for the components and `harness where --ways` to follow a workflow through the code.
  Use [`harness ways`](ways.md) for the project's declared ways and their last results, and `harness ways run` to compare two versions.
- *Before searching by hand* start with the [places beside an order](where.md#beside-an-order-it-stands-by-itself) or ask `harness where "the change"`.
  Inspect a definition and its callers with `harness where --show FILE:NAME`. Check what the map left out. On [152 changes](where.md#how-good-it-is) it found 79 % of the files and 64 % of the places.
- *Before handing in* use [`harness reach`](reach.md) for similar places you may have missed. When reading a repair, use `harness reach --users BASE..TIP` for callers. Both read committed changes.
- *One map for all.* It is made from the commit itself in seconds, once for each commit and machine, and kept outside the repository. What a working copy has
  otherwise is read at the moment of the question. So it is never out of date, nobody edits it, and twenty agents who ask at once get their answers from
  one map.
- *The parts keep their number, name and place* from commit to commit, so that a person who knows the picture finds everything again.
- *For the person:* a page for each project, drawn from the same map: the parts of the program and how they hang together,
  where agents are at work now, what changed this week, what is live. It is a page in Colophon (piece 11).

**Where:** `harness_core/reach.py` reads every place of a program in Python, TypeScript and JavaScript and what it uses. `where_map.py` keeps that, `where_rank.py`
finds, `where_parts.py` groups. Other languages come when a project needs them, and [what each costs](where.md#another-language) is known.

- *For what was said and decided:* an agent that searches all recorded conversations with its own tools reads up to 22 GB for one question. The
  quick way (`harness history find`) is named to it at that moment, once.

**How we see that it helps:** [`harness numbers`](numbers.md#whom-the-picture-of-the-program-reaches) shows how many Claude and Codex conversations got the overview.
Compare searches by hand and letters read in the first ten steps with the week before it arrived. The work and model can differ between weeks.

**When it goes:** if a provider brings one that does as well on the same 24 changes, or if agents don't ask it.

### 11. Colophon shows by itself what is happening

**For what:** Colophon is where people see and steer the work: tickets, roadmap, documents, pages, finished walks. Its tickets can show the current
state, steps, outputs and who is at work, but only what an agent types in. Counted on 27 December: of 32 tickets in work in three projects 8 said what was
going on, all in the one project whose lead asks for it. Of its last 100 finished ones it was 11. The harness's own ten said nothing.

**What the harness does:** what agents say and do anyway goes into the ticket by itself, at once if a person wants to know it and else within half an hour. No model,
and not a word in any conversation. [What shows when, and whose words are whose](work-tickets.md#what-happens-shows-on-the-ticket-by-itself).

- *Nothing is published again and again.* Each publish makes a new version of a page, and that has already filled Colophon up once. What changes often is
  data that Colophon keeps once for each project and draws when somebody opens it: how far each piece is, the four numbers (3), what is live, the
  map (10). A page is published only for something that is finished: a walk, a report. The board that is published today goes when that is there.
- *Only one writes.* No agent edits a map, a page or the state of a ticket. One program for each project does it, from the code on the main line and from what
  the harness knows. It names the version of the ticket it has read, so it never overwrites what a person has just written. What a
  person or an agent writes themselves stands apart from what the program fills in.
- *The other way round:* what a person writes, answers or decides in a ticket reaches the agent that works on it within seconds, as a word of the person. If
  they move it to "For an agent", [it starts its agent by itself](ticket-starts.md): a thread reads the program, writes the whole order into the ticket, and builds it after a yes. One
  thread for each mark, the lead of the project leads it, and each project says for itself who may mark and how many at a time. It is on for the harness first.

**What gets built in Colophon itself:** the starting page of a project that is drawn from this data, with its map. Everything else that people need is there
and gets filled first. Then we see what they still miss.

**Where:** `ticket_of.py` says which ticket a thread works on, `ticket_facts.py` gathers what is known, `ticket_shows.py` makes the words, `ticket_writer.py` is the one writer,
`ticket_back.py` brings a person's words back, `ticket_starts.py` starts the agent of a marked ticket, and `ticket_stays.py` keeps it going. None of them needs `board_page.py`, `board_send.py` or `board_timer.py`, so those can go with the board.

**What Colophon lacks for it:** one call for the words, the steps and the status together, which would make one row in the history of what are three now. A conversation field that takes the
number of a helper's thread, so that its link needn't stand in the text. In the history of the words, that a program wrote them.

**How we see that it helps:** every ticket in work says what is going on, and no agent typed it for that. And the person asks less often what is
happening.

A ticket that starts its agent stays if seven of the first ten go live without another order. Before, each of them needed a conversation.

**When it goes:** if nobody has opened a ticket or the starting page for 60 days. That a ticket starts an agent goes if nobody has marked one for 30.

### 12. Which machine is empty, partly used or full

**For what:** whoever hands out work has to know where there is room. On 27 December the main server stood at a load of 34 with 18 processors while another machine had 13 of 14 idle, and the list of machines said it in nine blocks
of text, three machines twice, two without a number, and none with a word for it. The person: "knowing what is full, partial and empty and how much memory, cpu, diskspace and other meterics like I/O".

**Before assigning work** read [`harness machines`](room.md#which-machine-has-room) for CPU, free memory and disk, I/O wait and the reason for each state.
Use `harness machines --details` for provider limits, pauses and queues. `empty` requires all main readings to show room. One resource can make a machine `full`.
Missing measurements can mean `partly`. A machine with no current answer is `away`.
Check [`harness work place "the task" --files PATH`](neighbours.md#before-a-thread-is-opened-harness-work-place) for overlap and placement.
An empty machine grants no permission and a suggestion reserves no room.

**Running** counts open threads with a running turn. **Requested** counts queued, preparing or starting turns. Threads waiting for an answer count in neither.
Messages behind a turn add no agents. If a current login lacks a count, that host total stays unknown. Count heavy runs separately and only once per manager.

**From others:** Slurm shows thousands of machines [with these words](https://man.archlinux.org/man/sinfo.1.en): idle, mixed, allocated, down with a reason.

**Where:** [room](room.md) has the numbers, and `places.py` makes the choice. Ticket HARNESS-38.

**How we see that it helps:** the last thirty starts played again: how many went to a full machine while another was empty. **When it goes:** if nobody has started anything on a second machine for 30 days.

### 13. Lead, captain, writer

**For what:** one lead who talked with the person, handed out, read every difference and put every piece on the line had 14 pieces in hand on 27 December, and finished ones waited for them for up to half an hour. The person's words
came in between.

**Who acts next.** The lead decides and hands out work. A captain owns one subject through delivery and reports what is live, stuck or needs a decision.
A writer has one piece and [hands it in once](desk.md#as-an-agent) with `harness desk say` and `--ready`.
Use [`harness desk open`](owner-words.md) for promises to the person, [`harness desk graph PIECE`](graph.md) for the writer, captain and lead,
and `harness desk graph --waits` to find who can unblock a piece.

**[Changing hands](desk.md#as-a-lead).** The first project lead declares the role with `harness desk take-over project`.
An authorized successor to a lead or captain runs `harness desk take-over THREAD` once for the whole desk. To take only selected writers,
preview `harness desk mine WRITER_ID` and add `--yes` for that selection. Check `harness desk` for their pending questions, readings and hand-ins.
Verify that the sibling team kept its writers and open work.

Keep the [handoff record](../skills/lead-handoff/references/record.md) private. Carry forward deadlines in the owner's time zone, Stops and limits on access.
The transfer stays pending until the receiver explicitly accepts the scope and revision and the previous holder stands down for that work.
Name who owns each pending action and check its result before retrying.

**From others:** agents of equal rank with one shared list blocked each other. Planners, planners for parts below them, and workers who know nothing of each other lasted ([Cursor](https://cursor.com/blog/scaling-agents),
[a year later](https://cursor.com/blog/self-driving-codebases)). One more role that did everything was overloaded there, and went.

**Where:** `leading.py` and `who_hears.py` know who stands over whom, [the graph](graph.md) shows it. Ticket HARNESS-39.

**How we see that it helps:** how long a finished piece waits until it is on the line, and how many lines reach the lead in a day, before and after. **When it goes:** if a project's captains hand in less in two weeks than its lead did alone.

## Learned while building

The newest first. One or two lines each: what happened, and what follows for the next piece.

- **28 Dec, 21:15.** One idle reading sent twenty starts to eight cores while sixty-four cores got none.
  Recalculate processor demand and free memory per promised start on each choice, including other logins on the host.
- **28 Dec.** A [context refresh](compact.md) leaves ownership unchanged. Use `harness compact files` to recover the file list. The proposed public handoff aid is still in review.
- **28 Dec.** A [queued message](waiting-messages.md) can wait behind an unrelated turn. [`harness desk note --matter N --to THREAD`](owner-words.md#when-you-give-it-to-somebody)
  tracks a turn's start. Look for acknowledgement of the task itself before reporting receipt.
- **28 Dec.** Two revisions can share a title and timestamp. Check [`harness desk who-read BASE..TIP`](readings.md#who-has-read-which-commit)
  and compare the changes before carrying a verdict across a rewrite.
- **28 Dec.** The installed legacy Git guard silently does nothing. Its proposed replacement is inactive. A `PreToolUse` entry alone proves nothing about enforcement.
  Check [project-owned hooks](workspace-hooks.md) separately and use [`harness leak status`](protect-a-repository.md) for Git's leak checks.

- **27 Dec, 19:11.** One host can have several logins. Combine their active work, retain each login's provider
  reading and use the tighter of their capacity estimates. A helper's alias must never displace the host's own name.
- **27 Dec, 19:22.** A probe of the state folder can give the opposite answer to a check in the job's folder.
  Probe the same filesystem at selection and at admission. Apply a backing drive only to the volume it backs.

- **27 Dec, 18:33.** A run can still use the idle processors and free memory it was promised.
  Subtract only the unused part of that promise. Size agents and runs as alternatives against the same remaining space.

- **27 Dec, 18:13.** A machine with idle processors can still be full because its jobs are waiting for the disk.
  Use the machine table's judgement before a launch and keep the receiving machine's own checks.
- **27 Dec, 18:00.** One login saw only 5 GiB free. A later reply from another login could not read its settings and hid the warning.
  Keep the newest usable disk reading for the machine. If the backing drive itself is missing, space stays unknown.
- **27 Dec, 17:14.** An inventory host appeared in the version list and vanished from the machine table because no project could send it a checkout.
  A host can report its measurements without accepting work. Use its installed command and leave its permissions alone.
- **27 Dec, 16:30.** Two pieces were each read, green and right. Put together they would have kept the listener from starting on every machine: one had brought two new parts, and the other a list in which every part must stand. The walk of
  the main ways on both together found it in four minutes. Follows: what is tried is the version that goes out, never each piece alone.
- **27 Dec, 15:56.** Every message to an agent in the middle of its work began with a sentence that told it to hold on to the older order where the two differed. The person had said in November that new words don't cancel old
  ones, and an agent had made the opposite of a correction out of it. It ran for five weeks. Follows: what is added to a person's words is marked as added, and a sentence that goes into every message is read once a month by somebody who asks what it does.
- **27 Dec, 15:12.** The page for people waited half a day for a yes to its picture, while the data for it was there. The person: "why wasn't it drawn why isn't it live". Follows: a first page with real data goes live, private, and the
  person says there what should be different.
- **27 Dec, 16:30.** Eleven names in the machine list reached eight machines. Two accounts can answer for one computer and have different rules for starting work.
  Count the computer once by the identity it reports and keep both answers when choosing where a job may go.
- **27 Dec, 15:10.** The person asked for the seventeenth time in three days why there are so many tests. 336 test files had become 69, with 4,112 cases in them: one sentence of theirs, "at most 100 files", had been
  taken for the order, and "collections of tests that somebody has to keep" under [What we don't build](#what-we-dont-build) for a line about others. In 29 versions the tests had stopped two, both for no reason. They are gone now, and
  the main ways stay. Follows: an order is carried out when what it is for is there, not when its number fits.
- **27 Dec, 15:00.** The map of the code had been live for half a day and had reached 23 of several hundred conversations. It was tied to one kind of beginning, and everybody else never heard of it. Follows: on the first
  day of a new part count who gets it, out of how many.
- **27 Dec, 14:55.** The person had asked for plain CI/CD from one server to the other. What was built for it had alarms, a way back and a list of six grave faults, and nothing was live. Follows: build what was asked for, let it be
  used, and only then ask whether more is wanted.
- **27 Dec, 14:50.** The guard of `git push` was changed so that a lead between two turns may push. With it came helpers of other machines and threads that had been stopped. Follows: before a rule is loosened, list every kind of
  thread there is, and say for each whether it may.
- **27 Dec, 14:57.** What each machine says of its pieces had got two more numbers. The trial gave these rows straight to the page of either version, and all was well. On their way to another machine they go through a
  door that takes six numbers and no eight, and with them everything a machine says would have stayed at home. Follows: what travels is tried on its whole way, with the version that is live at the other end.
- **27 Dec, 15:10.** A reader's findings could wipe the conversation of a writer who was at the next piece already. The repair compared the commit, and the next reader found two more ways in. Then all ways were written
  down before the second repair: 22 cases, and the version that was read was wrong in 12, eight of which no reader had named. Follows: before one place is repaired for the second time, write down every case and what has to
  come out, and ask what has happened since instead of comparing names.
- **27 Dec, 15:10.** The pretended T3 set all waiting times to zero before each look, so no proof of "it begins by itself after `go-on`" said how long that takes. In one case it could be an hour. Follows: whatever promises
  a time gets one proof with the real waiting times.
- **27 Dec, 14:45.** A piece of four commits had its yes, and the release still held it for refused. On the main line each commit has another number, and only the last one of a piece was compared with what
  the reader had read. Follows: when a piece is put on the line under other numbers, ask for each of its commits whether its yes was found. Of 230 commits 16 had one that nobody saw.
- **27 Dec, 14:25.** Two parts were on for every second thread only, so that somebody could count later whether they help. The threads in which the person writes had nearly all fallen into the other half: in nine hours 1 end of
  a turn was read and 38 weren't. Follows: what is finished is on for everybody the same day, is held against the week before,
  and has a day and a number by which it goes again.
- **27 Dec, 14:20.** The person asked for features, and beside ten of them they got an agent that took parts out. They had said the evening before: "we need to make things better not just remove things". Follows: nothing
  is begun that leaves people with nothing new to use, as long as something they asked for is open.
- **27 Dec, 14:15.** The next reader found the rule of 12:15 broken once more, inside the very function that was written for it: a ticket with work in two repositories asked the first one, which had never had
  the commit, and that one gave back what was kept as if it had looked. Every test had only one repository, and most real tickets have two or three. Follows: count the real rows first, and a test has at least
  as many of each thing as most of them.
- **27 Dec, 14:12.** A piece had been checked against the version before, and by then a newer one was live, with part of the same piece in it. Its repair knew a form that no machine had any more and not the one they all had.
  Follows: "the version before" is asked of the machines in the minute of the trial, and never taken from memory.
- **27 Dec, 14:11.** Two readers had needed two rounds for five grave faults in one piece. A program that plays days at random, with all who write there, against five rules found the same five on the old commit within a minute,
  and seven kinds that nobody had seen. Follows: where several write to one record, such a play comes before the first reader.
- **27 Dec, 14:05.** A piece whose reader had said no was put on the main line because its repair was due the same day. The release holds what has a no, and eight good commits waited behind it. Follows: what has a no
  doesn't go on the line, whoever thinks it may.
- **27 Dec, 14:00.** A preparation of ours that was to make another program start faster kept 17 to 23 GB of memory busy and made one of eight requests to the disk, all morning. Nobody had measured it, because it was
  there to help. Follows: what is meant to help is measured like what hurts, before it runs for hours.
- **27 Dec, 13:58.** The main program of a machine had its right of way for the disk written in its settings, and nothing ever applied it: the disk has no scheduler that reads the number. Follows: a setting
  counts when its effect was measured once.
- **27 Dec, 14:15.** The player of random days found two faults that neither 74 proofs nor the reader had seen: a verdict was lost because a lead said `go-on` in the same moment, and a reader that was given up went
  on reading for nothing. On the version before it breaks a rule on 15 of 40 days, on the repaired one on none of 48. It was there within a quarter of an hour, because the tests have a pretended T3 already. Follows:
  whoever has one begins with the player, and not with single proofs.
- **27 Dec, 14:05.** 59 proofs of a piece were green, and its reader found that a resting helper never heard its verdict, or could get the findings of another piece. In every proof a stand-in had taken the place of
  the waking and of the packet. Follows: what a stand-in replaces is written down as not shown, and one proof goes the whole way with the real function.
- **27 Dec, 13:45.** Three pieces in which several write to one record (a ticket, a Stop, a version) came back from their readers two and three times, each time with new grave faults, although every repair was right.
  The lead had read two of them whole and had nothing against them. Follows: such a piece gets a program that plays random days against its rules, before anybody reads it, and it first has to find the known faults
  on the commit before. [TigerBeetle](https://tigerbeetle.com/blog/2026-08-20-protocol-aware-dst) works like that, and [Datadog](https://www.datadoghq.com/blog/ai/agentic-property-based-testing-with-ephyra.md) found
  535 unknown faults that way in 26 programs with good tests.
- **27 Dec, 13:40.** "Codex didn't answer" was "there is no `codex` in the path of a plain ssh call", for days and on two machines. Follows: a program that can't be found is told apart from one that says nothing.
- **27 Dec, 13:30.** T3 puts a thread to rest by itself whenever a turn of it ends, if it was begun from another machine, and our own words for that were "somebody has
  settled it". Follows: what T3 does by itself and what somebody has done look the same in its list. Who it was stands in the name of the order.
- **27 Dec, 13:20.** All calls of all commands were counted. The old way of a work item, 4,400 lines, had had no user since the desk came two days before, and nobody had said so. Follows: the order for a new part names what
  it takes the place of, and that goes as soon as the new one has carried the work for two days.
- **27 Dec, 13:15.** A check before a push knew a lead only while one of their turns was running. A release takes ten minutes in the background, and it was refused in the 93 seconds between two turns. Follows: what somebody may
  do is asked by who they are, never by what they happen to be doing in that moment.
- **27 Dec, 13:08.** A trial on a copy of our stores had put itself into six services and a hook of two machines: the start of a conversation finishes a half installation by itself, and took the copy for one. Follows: a
  trial with a store of its own may start nothing but a local Git, and nothing of ours installs for a second store.
- **27 Dec, 13:05.** The disk of a machine had been measured in gigabytes, and what hurt most wasn't on that list: one search for a file name over the whole disk read little and made more than half of all requests for
  sixteen minutes, and every read of T3 waited 50 ms. Follows: a disk is measured in requests and in how long each waits, and once more after your own work has stopped. 31 % became 5 % that way.
- **27 Dec, 13:05.** Two pieces were green, each by itself, and together one file was 36 lines longer than allowed. The quick look before a version stopped it, and nobody was disturbed. Follows: whoever hands
  in on top of an older line looks once at the two together, and the look before a version is what holds when somebody forgot.
- **27 Dec, 13:00.** What we put around a message was found again by its headings, and an order with the same heading in it was cut there. Sent once more, it would have had no restriction any more. Follows: where
  somebody's text ends inside ours, a length in our own part says it. A word can't, and a length beside their text can't either, because both can be copied with it. And what
  another machine has to understand stays as the version before knows it.
- **27 Dec, 12:52.** T3 puts a thread to rest in the second in which its turn ends, and what the thread had begun came to its lead instead of to itself. Follows: ask who put it to rest. What a program does by itself is nobody's
  wish.
- **27 Dec, 12:50.** The lead had read a piece whole and had nothing against it. A reader of another provider then found six grave faults, and all six broke three rules: what stands there now is the truth, a list
  belongs to one agent, a word counts from when it was said. Follows: a repair is ordered by the rule and not by the point, and its writer names every place where that rule has to hold.
- **27 Dec, 12:50.** Two orders to T3 belonged together, and the one that can't be taken back went first: with the line cut in between, nobody would ever have heard how that task ends. Follows: of two
  such orders the one that can't be taken back goes last, and what is compared before is what somebody has read, not what stood there when the command began.
- **27 Dec, 12:28.** A piece that only takes something out changed, beside it, which folder counts as one project, and all grave points of its reader lay there. Follows: taking out and changing a rule are two pieces, also
  if the one needs the other.
- **27 Dec, 12:15.** T3 can be told that its report of a finished helper isn't needed, and one trial showed that nobody then reads it twice. On a day of real ends 25 of 60 late ones had more turns in the same round,
  whose answers would have been lost with it. Follows: whatever keeps a message from somebody is tried on the days that have gone wrong, not on one that went well.
- **27 Dec, 12:15.** A reader found six faults in one piece. Five had one cause: what was kept counted as an answer, and "I can't see it from here" counted as a no. So a machine that brings nothing out
  took "live" back from the one that does, and one that had slept went on writing with what it knew before. Follows: a question that not everybody can answer has three answers. The third one writes nothing, and
  what was kept only fills that gap.
- **27 Dec, 12:10.** T3 told leads 620 times in three days that a helper was "cancelled" which worked on, and one of them told the owner that it had been stopped. Our own text had asked
  the helpers for the call that causes it. Follows: before a text tells an agent to call something, try who else hears of that call, and what.
- **27 Dec, 12:06.** Three of nine machines had a program of ours that was three versions old, and no look had said so: the list for all machines asked only whether it is there. Follows: what has to be the same
  everywhere stands in that list with its number in the path. Then an old one counts as missing, and each machine fetches the new one by itself.
- **27 Dec, 13:05.** The harness was played in ten public projects that nobody here knows. It left nothing behind and was mostly quiet, but it said "no folder of migrations here" beside 70 of them, "0 routes" where it can't
  read them, and "eslint passed" where nobody uses eslint. Each part had looked for itself, in 28 modules, and took "I can't read that" for "there is none". Follows: what a part needs of a project stands
  [in one list](needs.md), and an answer says for what it is before it says that there is nothing.
- **27 Dec, 11:58.** A helper repaired its second piece, and its commit didn't have the word that its first order had asked for in every commit. That order was named in the last line of the packet, and nobody
  read it. In the first line, as the thing to do before anything else, it was read. Follows: what somebody has to do stands at the top as an order. A note at the end is for whoever looks for something.
- **27 Dec, 11:50.** With the old Team went a rule that nobody had written down: its store made 642 of 671 plain folders on one machine belong to their project. Follows:
  before a store goes, ask old and new the same question for every folder that is in use, with a control that has to show a difference.
- **27 Dec, 11:45.** One limit for a whole packet had let the long orders push out what was decided and the order itself, in two of three repairs, and nothing said so. Follows: parts that share one room take it from each
  other, and the most important one can be the one that goes. Each gets its own, and whatever is cut is named with the way to it.
- **27 Dec, 11:40.** The program gave out 30 known faults in a morning, and 19 of them to more than one agent, up to five. 6 were doubles, because one reading called them older and the next one due today. 7 had been given
  out by a person's agent two minutes before. 10 went to everybody but their writer, who was called FRESH READER and so was taken for a reader. Follows: count what went out to whom before you change the rule for it.
  And a name says nothing for sure about what somebody does, what they have handed in does.
- **27 Dec, 11:36.** A look of ours into the store of another program had no end: for eleven minutes it kept that program from emptying its write log, which grew to 738 MB, and everything there got slower. It was found
  because another agent watched that log. Follows: whoever only looks sets how long the look may take (`timeout 10`), and asks by a whole name and not by an end of one, which reads everything.
- **27 Dec, 11:35.** A module that nobody imports can still be needed: a hook entry on some machine starts it by its name (`ticket_gate`, `team_gate`), and refuses
  every step without it. Follows: before a module goes, look for its name in what earlier versions wrote into settings, too.
- **27 Dec, 11:34.** Two readers had been at work for 45 minutes, by what we saw. They had given their verdict after 21. The one program that writes down every step was that late. Follows: before anybody calls an
  agent slow or stuck, they ask its own log. And a machine whose main program is full takes no new helper, however many processors are free.
- **27 Dec, 11:15.** "All tools of T3 have this name there" stood beside a hook for Gemini, and one tool has another. So the rules for leads would have come a turn late, and no test could see
  it. Follows: with which names a provider calls a tool is read in the program that offers it, not in our own comment.
- **27 Dec, 11:10.** One machine nearly stood still, and the largest single program on it was one of ours: to keep 2 GB of a store in memory it read and took apart 186,000 messages every two minutes. To touch
  the same pages costs a sixth. Follows: whatever runs all the time says what it costs in the hour, and it does only the part that is needed for its purpose.
- **27 Dec, 11:05.** Our own call for the tickets of one project had listed those of every project for weeks. The other program took an option that it doesn't have without a word. Follows: a command that gets a word it
  has no use for stops with an error before it reads or writes anything. And whoever builds on an answer looks once whether it is the answer to their question.
- **27 Dec, 11:00.** "You have 8 seconds" was counted by the other machine from its own start, two seconds late, so it could still send when the asker had long gone on. And "done" anywhere in a message counted as a
  hand-in, also in "phase 1 is done, now phase 2". Follows: whoever gets a time limit from another machine says first when it began, and what begins somebody's conversation anew needs a sign that can't be there
  in the middle of the work. A word is none, but a word as the last thing that was done is one.
- **27 Dec, 10:55.** The reader told an agent "they wrote: install it now", out of "Wait, don't install it now", because it looked for the words and not for the sentence, in every message and not in
  one. Follows: whoever quotes somebody names the message, and quotes the whole sentence. A second, small question that only looks for what speaks against it removed more wrong lines than any wording.
- **27 Dec, 10:50.** A new limit for full machines would have turned away 54 of the 232 real starts of the last day. After it was tried on them it was 12, and each is told why. Follows: before a limit becomes a wall,
  a whole real day is played through it.
- **27 Dec, 10:47.** Two branches had raised a shared number to the same next value, and Git put that together without a clash. Follows: what several branches add to is a list with one line for each of them,
  never a number. Then two new lines clash, or both stay.
- **27 Dec, 10:35.** A thread that was waiting for its reader heard nothing that came in the meantime, and "it has ended its turn" was said of threads that had only handed something out. Follows: waiting for somebody is
  a state of its own, beside working and being finished.
- **27 Dec, 09:40.** A default that pointed into the home folder was worked out when the file was loaded, so a trial with a home of its own still wrote into the real one. Follows: where something lies is asked at the
  moment of use, and a trial is watched once for what it writes outside of its own folder.
- **27 Dec, 11:15.** "All tools of T3 have this name there" stood beside a hook for Gemini, and one tool has another. So the rules for leads would have come a turn late, and no test could see
  it. Follows: with which names a provider calls a tool is read in the program that offers it, not in our own comment.
- **27 Dec, 10:45.** A better order of the places won 6 of 163 real orders. On 100 that nobody had looked at before it won none. Follows: some orders are kept apart before the
  first trial, and only what they say goes into the hand-in.
- **27 Dec, 10:40.** Old orders were measured with the title that their thread has today. It was often written anew when the work was known, so it gave the answer away. Follows: what is
  measured afterwards takes only what was there at the time, or says what it couldn't take out.
- **27 Dec, 11:40.** Whoever handed in got a call of 6,000 letters to copy and send, and then a child whose end woke them. 5 of 373 were never sent, and in 5 of 22 the writer's turn was open until the reader had ended. Follows: what a program can do
  itself it doesn't hand to an agent as text to pass on.
- **27 Dec, 10:42.** The new question who has room left out four of our six machines, because they had said "no agents of others". Their own writers would have got no reader at all, and every test was green: each had a machine that takes
  everybody. Follows: before a new way takes the place of an old one, ask it once with the real settings of every machine.
- **27 Dec, 10:36.** Whoever has named no reader was to get one by itself. Of 40 real hand-ins like that only 6 needed one. Follows: before a rule begins something by itself, hold it against 40 real cases. If they can't be told apart, ask
  once.
- **27 Dec, 10:50.** One setting of Git was told to every agent at its start, 299 times on one day, and it took a day until somebody changed it. Most of what a start said about the harness lay on the right desk
  already. Follows: before a line goes into a start, ask who can act on it. If it isn't whoever begins, it goes to that desk once and not into the start.
- **27 Dec, 10:50.** A person's own rules were replaced on every machine, and each of them said "nobody has changed them": the copy was kept, and the line for it was left out because it was the first time.
  Follows: what makes room for something of a person's is said in the place where they look, above all the first time.
- **27 Dec, 10:50.** A program took a rule for outdated because of a file that had never been there, and to find out it asked each word for its help, which starts some of them. Follows: only what was seen
  there once can be gone, and a word is asked only where a command has others below it.
- **27 Dec, 10:50.** One question over 96 rules found one pair the first time, three the next, and others the third time. Follows: such a question is asked again until an answer brings nothing new.
- **27 Dec, 10:47.** Two branches had raised a shared number to the same next value, and Git put that together without a clash. Follows: what several branches add to is a list with one line for each of them,
  never a number. Then two new lines clash, or both stay.
- **27 Dec, 10:45.** A better order of the places won 6 of 163 real orders. On 100 that nobody had looked at before it won none. Follows: some orders are kept apart before the
  first trial, and only what they say goes into the hand-in.
- **27 Dec, 10:45.** Three places decided for themselves whether a repair is live, and each had another answer: one took the hour of the hand-in, one the main line, one said yes for a commit that it couldn't find.
  Two tickets said "Live" too early because of that, and 138 repairs were never looked up because nobody had said in which repository they are. Follows: a word that a person relies on is decided at one place, and
  "I can't see it" is an answer of its own there, never a yes.
- **27 Dec, 10:42.** The new question who has room left out four of our six machines, because they had said "no agents of others". Their own writers would have got no reader at all, and every test was green: each had a machine that takes
  everybody. Follows: before a new way takes the place of an old one, ask it once with the real settings of every machine.
- **27 Dec, 10:40.** Old orders were measured with the title that their thread has today. It was often written anew when the work was known, so it gave the answer away. Follows: what is
  measured afterwards takes only what was there at the time, or says what it couldn't take out.
- **27 Dec, 10:40.** The new rule for who leads named ten writers more, because Claude's own small helpers have threads in T3 as well. And of two cases that seemed to prove the fault only one did. Follows: a new
  rule runs over all real threads before it goes in, and whoever is new in it is looked at by name.
- **27 Dec, 10:40.** A made-up case failed five times, and the model was right: "hold until tomorrow" was over by the calendar of the day of the trial. Follows: a trial on older moments says what time it is.
- **27 Dec, 10:36.** Whoever has named no reader was to get one by itself. Of 40 real hand-ins like that only 6 needed one. Follows: before a rule begins something by itself, hold it against 40 real cases. If they can't be told apart, ask
  once.
- **27 Dec, 10:35.** A thread that was waiting for its reader heard nothing that came in the meantime, and "it has ended its turn" was said of threads that had only handed something out. Follows: waiting for somebody is
  a state of its own, beside working and being finished.
- **27 Dec, 10:32.** A piece was taken in while its reader was still at work, and ten minutes later the reader had found that it could begin a helper anew in the middle of its work. It was taken back before it
  went live. Follows: what can end, wake or restart somebody else's work waits for its reader. What can't may go first.
- **27 Dec, 10:25.** "Of 100 changes 8 had to be repaired" was wrong for the largest project, it is 38, and for the harness 51 instead of 30. A repair in the same push as its fault had
  never counted, so whoever pushed seldom looked good. Days with one large push looked best of all. Follows: a number about work is tried once with the same history at another pace. If it changes with that, it counts the pace.
- **27 Dec, 10:25.** The sample that "nobody has seen" had been seen: the part had only moved into another file. Follows: what has to stay unseen is kept by what was seen, not by who says that they are new.
- **27 Dec, 10:25.** A part that does harm came out as "better", because half of the trial were moments that are only one in six in real life. Follows: whoever picks rare cases on purpose
  weighs them back at the end.
- **27 Dec, 10:25.** An outside reader's repair for the hours would have made them wrong: they took the time of a commit for the time it went out, and a release of 313 had waited for 20 hours. The finding was right, the
  repair wasn't. Follows: a finding and its repair are checked apart from each other.
- **27 Dec, 10:12.** Everything on one machine was slow for a day, and what agents wrote came up to 40 minutes late. The one program that all of it goes through was at a full processor, and two thirds of its
  work were 143 finished pull requests of one thread: whoever opens that thread asks for all of them again. That had also used up the hourly limit at GitHub for our own versions. Follows: if everybody waits, ask
  first what the one program does that all of them need. And a list that only grows needs somebody who takes the finished ones off.
- **27 Dec, 10:05.** "A ticket starts its agent" had 4,087 green tests and failed at its first use, because the other program doesn't take a page from "-". Only the stand-in in the tests did. Follows: whoever talks to
  another program does it once with that program itself before the hand-in, as a dry run where there is one.
- **27 Dec, 09:53.** A Stop that a person had pressed was lost because only the newest turn was asked. A message had begun a turn, that one failed at once, and the newest turn then said "no account" and no longer
  "stopped". So 33 agents were woken. Follows: what a person has decided is a record of its own, and nobody reads it off the last thing that happened.
- **27 Dec, 09:40.** A default that pointed into the home folder was worked out when the file was loaded, so a trial with a home of its own still wrote into the real one. Follows: where something lies is asked at the
  moment of use, and a trial is watched once for what it writes outside of its own folder.
- **27 Dec, 09:32.** Ten pieces had their steps in files of their helpers, and a person who opened the ticket saw "No to-dos yet". Follows: what a person is to see is filled from what agents do anyway, in the place
  where that person looks.
- **27 Dec, 09:30.** A helper repaired what a reader had found, and then told nobody: the conversation that knew its lead's thread was over, and the packet didn't name it. Follows: a trial of a new beginning runs until
  the helper has handed in again, not only until it has begun.
- **27 Dec, 09:26.** The next version of T3 rewrites all old messages when it starts: 20 minutes from a cold disk, 2 with the messages in memory, and it gives up after 30. Follows: before a program with a large store
  is updated, its conversion is timed on the real one, read only.
- **27 Dec, 09:20.** A script that went to another machine over standard input stopped in its middle, because a command in it had read the rest. Follows: in such a script every command gets `</dev/null`.
- **27 Dec, 09:20.** A version was held, and its lead was asked to accept "None": one step had 60 seconds and took longer, because this machine was busy. The same check takes 6 seconds on
  a machine with room and 69 here. Follows: a time limit is only there so that nothing hangs for ever. It is an answer about whoever was busy, never one about the work.
- **27 Dec, 09:20.** The packet came for 3 of 231 messages from another machine, and the machine was only the first of four reasons: T3 puts each delegated thread away at once and names its lead elsewhere,
  most helpers hand in with a message and not on the desk, and leads change. Follows: before a way is opened, let the finished rule run over what really happened last week, and count each "no" by its reason.
- **27 Dec, 09:15.** "How long is this conversation" was read from a field that is one turn behind, or from before it was summed up: 13 of 171 stood on the wrong side of the limit. The last turn has it right.
  Follows: a number that decides something is held against a second source once, on real rows.
- **27 Dec, 09:10.** `timeout -k 10 60 …`, which our own rules ask for, was no known beginning of a check, so those checks were missing in every packet. And one pattern took 7 seconds for a paragraph of
  16,000 letters, because it was tried at each letter. Follows: patterns are run over real commands and real long messages before they go into a hook.
- **27 Dec, 09:00.** A version that was green everywhere stayed all the same: one step of it builds the package on the machine that everybody uses, in at most 60 seconds, and that machine was full. The lead was then
  asked to accept something that nobody had looked at. It was the third step of this kind in one night. Follows: when a step fails because a machine is busy, all steps with a fixed time or a fixed machine are looked
  through at once, and "nobody could look" never reads like "it is held".
- **27 Dec, 09:00.** Who leads a project was worked out from what lay open on desks, and named the lead of a part with 33 lines, and for the harness the lead of another project. Four other signs were
  held against eleven days, and none was right on all of them. Follows: what somebody knows for certain is said once and shown. A program that works it out is wrong on just the days on which it changes.
- **27 Dec, 08:55.** Somebody tried on the live program what they were only to read about, and the command was gone for everybody for some seconds. Two others asked T3's whole store of 50 GB a question that ran for five
  minutes. Follows: a reader's order says at its top what must not be tried where, and what can exchange the live program asks who calls it.
- **27 Dec, 08:50.** A version took nine minutes, and in five and a half of them it was only watched while the next one lay there. Follows: what waits for the end of something
  is prepared while that lasts, and only the last step waits. And it is thrown away with what it was to follow, or it would go out against something that isn't there any more.
- **27 Dec, 08:50.** A person stopped the agent of a ticket, marked the ticket again, and nothing happened: what we send wakes nobody whom somebody has stopped, and that rule was right until then. Each step had
  worked alone. Follows: a way is walked back as well, stop and go on, and not only from the beginning to the end.
- **27 Dec, 07:00.** All was green in an invented project. With the real list of threads, read without writing anything, the harness's own tickets would have gone to the lead of another project, and another project had no place at all.
  Follows: before something is switched on, ask it on the real data what it would do.
- **27 Dec, 06:45.** 4,079 tests were green on another machine, and not one had seen the change: what isn't committed doesn't travel, and the first line of the run says so.
  Follows: commit first, then the full run, and look whether the new tests are in its list.
- **27 Dec, 06:45.** Two versions of the harness went out although not one of its ways could be gone: a service has no `~/.local/bin` in its path, and by hand it had always worked. It stood in a note at the end. Follows: "nobody could look"
  is an answer of its own, neither good nor bad, and it stops a version. And what runs by itself is tried once as it begins by itself, not from a shell.
- **27 Dec, 06:35.** An alarm for a larger start rang at once, and it was wrong twice: one day had more of the project with the longer rules, and on another
  T3 had handed over old conversations as orders. Follows: a number is compared only within one project, and a new alarm runs on the days
  that are recorded before it goes on.
- **27 Dec, 06:35.** The look that takes 3 seconds on two machines took 25 on the one with the largest store, because it asked once for each
  conversation. Follows: such a part is tried where most data lies, not only where nobody is disturbed.
- **27 Dec, 06:35.** The first version that went out by itself stood still for eight minutes: the main ways had asked only one machine for room, and three others were idle. Now they go where there is room, and what
  compares them goes along, so only the answer comes back: 42 seconds instead of four to ten minutes, with the same verdict for six pairs. Follows: whatever a version needs is asked for on all machines at once.
- **27 Dec, 06:30.** One machine alone called things wrong that weren't: one was too busy, one had no database. Follows: what fails on another machine counts when a second one says the same. That holds for every check that
  can go anywhere, and it costs a minute only when something is wrong.
- **27 Dec, 06:27.** A label was to be the mark. Of 48 labels in 9,089 changes not one came from a person: agents set them with the person's own sign-in. Follows: what only a person may say needs a step that
  the server refuses to programs. Whose name stands there says nothing.
- **27 Dec, 06:25.** A look noted what was new as seen, and then found that somebody was at work and began nothing. So the next version would have waited ten minutes. Follows: a look that couldn't act doesn't count.
- **27 Dec, 06:20.** An order as a whole finds fewer of its places than its title alone, 22 against 29 %. Both asked apart and then put together find 33.
  Follows: a long text is never one question to a search.
- **27 Dec, 06:20.** Whether an order wants a change can't be read from its words, but from what its lead has given along: a worktree of its own, or the role. Right in
  56 of 62, and wrong in one. Follows: first look at what somebody did, then at what they wrote.
- **27 Dec, 06:20.** Where a person's sentence led straight to changes it mostly said "yes, go ahead". What was meant stood in what the agent had said before.
- **27 Dec, 06:20.** "Hardly any helper opens a note" was right (4 of 198 because of the index), and the reason to take the index away was not: it is large on
  one machine only, and the folder in which somebody works doesn't say whether they lead. Notes that helpers had written lay in folders that nobody reads. Follows:
  before something is taken away, look who has it, on every machine, and what those do who don't.
- **27 Dec, 06:10.** The largest text in every conversation wasn't ours: the description of one tool of Claude, 8,500 tokens, and nobody ever called it.
  Follows: measure the whole start, not only what we write into it.
- **27 Dec, 06:05.** Of 445 known faults 92 open ones stood in no ticket, although every machine had a list and a program that compared them. Follows: what a person has to see is
  kept where they look, and a machine keeps only what hasn't arrived there yet.
- **27 Dec, 06:05.** Known faults were to be read by whoever opens a file. Over three real days that came to 6,100 letters for a conversation, 98 % of them about files that it never changed. Follows:
  a word about a file comes with the first change to it, and at the opening only one line, if something grave is there.
- **27 Dec, 05:55.** Of 38 tickets that would have said "stands still", a person had paused 31 on purpose with all others, and 2 were stopped by hand. Who had pressed Stop, when and why stood in T3 all the time, one table beside the
  state that we read. Follows: a state that
  a person sees comes with who wanted it so, and "nobody has said anything" is only said after looking there.
- **27 Dec, 05:50.** Three tickets were named as wrong. Two of them were closed, so nothing is ever written there, and on none did a Stop still hold: their lead had said it in a message. Follows: look first at the very cases that
  somebody names, and say on the spot what is true of them.
- **27 Dec, 05:45.** A lead who wrote one line to their own agent on the desk counted as led by that agent from then on. Follows: whoever is told something is not above whoever says it, so such a rule is tried
  in both directions.
- **27 Dec, 05:40.** Two of the harness's own checks called a sleeping laptop "stuck", each night anew: one because it has the version of before, one because it lacks a rule. Follows: whatever is brought to
  several machines knows three states, not two: has it, was away, answers and can't take it. Only the last is a fault.
- **27 Dec, 05:20.** Three helpers began their next piece with 285,000 to 361,000 tokens on their backs, although the packet was on: "New piece: X" was none of the known phrases, "comes first" in the next paragraph
  read as "not yet", and a message that had been taken out of the queue counted as a turn that broke off. Nothing said so, because "as it was" is how it fails. Follows: whatever steps aside
  without a word counts how often, and somebody looks at the first ten cases.
- **27 Dec, 05:20.** "It loads forty modules late, so it will mix old and new" was read from the code. Measured on a copy of the real stores, the way after `put` loaded none. But two other places did mix: the
  way back read its own code again from the new files, and a second version in the same run loaded the main ways only then. Follows: a danger found by reading is measured first, and then all places are looked
  at that have the same cause. And a test for it has to fail once without the repair: the first one here didn't.
- **27 Dec, 05:20.** Six of ten lines at the start of a conversation changed nothing, and one that did had been taken out the day before: where it stood, agents looked up what was
  said five times as often. Follows: with and without, before a text goes and before one comes. Days before and after don't tell it, because the work differs.
- **27 Dec, 05:12.** The map's maker was ended by the clean-up as soon as an agent's command came back, so no map was ever made anew from there. Twenty at once had been tried, but started by a program, not by an agent. All
  19 places that start something in the background had the same fault. Follows: what goes on after a command is tried from an agent's own shell, and looked at once more afterwards.
- **27 Dec, 05:00.** Counted by hand, our own texts cost twice as much as they did: when a conversation is summed up its record is copied, and every step stands there two or three
  times. That is why earlier numbers of words and steps were too high. Follows: whoever counts from records counts each step once, by its time and its text.
- **27 Dec, 04:45.** Four helpers were told a dozen times to settle with each other that they change the same place: it was this list, to which each of them adds a line. Follows: a notice about a clash
  knows the places where everybody only adds (`[neighbours] ignore`, now also one part of a file).
- **27 Dec, 04:40.** The quick looks of the way out were right for the harness and would have stopped two of the first five other projects for nothing: for lint faults that were live already, and by
  the rules for a public repository. Tried on 23 projects now, all pass. Follows: what stops something compares with what is live first, and is tried on every project that is there.
- **27 Dec, 04:38.** A version was on its way although the check of the types had just said no: both stood in one line, and nobody read the answer in between. Follows: the step that sends
  looks itself at everything that can be known within a minute.
- **27 Dec, 04:25.** Of the last 42 changes to the code of the harness 8 had a reader's yes on record, because its lead reads what is handed in and lands it anew. In the project with the most readers it
  was half. By the rule "every commit needs a yes" hardly anything would have gone out by itself. Follows: a project says whether landing is the yes.
- **27 Dec, 04:20.** The reader that looks at finished work by itself had never begun in most projects. The check before it measured every project by the rules of this public
  repository, where an e-mail address in a commit is a leak: of 17 other projects it would have refused all 17. Nobody noticed, because "refused" went to the desk as one line among many.
  Found only when a finished piece had waited 14 hours. Follows: a part counts as done when it has worked once in a second project that isn't like ours.
- **27 Dec, 04:15.** None of our own four finished pieces counted as live: a lead puts them together anew, so their commits are on no main line. Their lines are, more than 95 % of them, and
  of a piece that never came at most 26 %. Follows: whoever asks "is it in?" compares what was written, not only the number of a commit.
- **27 Dec, 04:15.** 3 of 46 open threads knew their ticket, although the order of nearly each had named it. Read from the order, the record and the title it was 15 of 42, and none wrong. An order that names
  three tickets gives none. Follows: an order names one ticket as its own, and the others as something else.
- **27 Dec, 04:15.** The map called its links between places sure, and nobody had measured it: against Python's own parser 65 % were right, now 95. And its search got a
  little worse with each commit, and one branch waited 85 seconds for each answer. No test would have failed. Follows for whatever keeps something: compare it once with
  something that knows, compare "went on" with "made anew", try the largest project, and read one real answer whole.
- **27 Dec, 04:15.** Our texts have 2.7 letters to a token, not 4. Follows: a limit in tokens is measured with a model once.
- **27 Dec, 04:15.** 13 versions that had broken something were gone through one by one. Seven had left a sign that a program can ask for, some of them signs that nobody had thought of before
  going through them. Six had left none: a wrong sentence, a command that few call. Follows for piece 7: the look catches what stands still or gets slow. What agents read is for the bench.
- **27 Dec, 04:15.** Processor time as a sign was dropped after measuring it: from one hour to the next it changes by two or three times without any new version. Follows: a sign is held against
  harmless days first, and only then against bad ones.
- **27 Dec, 04:05.** A person had paused all agents. An older program for accounts saw free room and told 33 of them to go on: it didn't know that somebody had pressed Stop. Follows: a pause
  is one state in one place, not a row of single stops, and every program that starts or wakes agents asks there first.
- **27 Dec, 04:05.** `harness work handoff --check` had been called 1,400 times in five days, in 136 conversations, and had said yes 8 times. It looked like one of the most
  used parts. But our own reminder had asked for it: when that went, the calls fell from 150 an hour to 3, with as much work going on. The one lead who really handed over wrote a page and ran
  `harness desk take-over`. Follows for piece 9: a call is no use yet. Look first who asked for it, and what somebody did with the answer.
- **27 Dec, 03:50.** The first table of the finished numbers called a small project "better" in tokens, 320 before and 0.1 now: others had done its work from another project. And
  the one bad day we knew of rang nothing, because the project was too young to have a week before. Follows: a new measure is held against days we know before anybody gets it. A version reaches
  all projects at once, so what a person says in all of them together is heard first.
- **27 Dec, 03:45.** All general rules stand in one file now, and seven machines had theirs eight seconds after it was put there. While comparing, one computer turned out to
  work by rules of August and October that had long been replaced: its file had once been marked "their own, hands off", and so nobody looked again. Follows:
  an exception for one machine says why and until when, like a rule.
- **27 Dec, 03:40.** A verdict on one week that draws the days again and again spoke up in 13 to 16 of 100 weeks in which nothing had happened, and the plan's own "a fifth worse on two
  days" in 33 of 100 nights. Follows for each rule that rings: let it run over real days in random order first, and count how often it rings for nothing.
- **27 Dec, 03:35.** One question to a small model over all 97 rules (11,000 tokens in, 3,000 out) named four pairs that said opposite things. All four were real, and agents had read them
  every day without a word. But which one holds only the person's words can say. Follows: a model may name a contradiction, a program or a person settles it.
- **27 Dec, 03:20.** Of 23 finished repairs two were worth taking in, 8 were in already, 13 went. Eight of these 13 repaired the same idea: each machine keeps its own copy of
  every known fault, and the copies have to agree. How often each fault had really happened was counted only now, mostly never. Follows: before a repair is ordered, the records
  say how often it happened. And if a third repair comes for one idea, the idea is changed, not its code.
- **27 Dec, 03:20.** The main ways found none of 30 real faults drawn by lot, and all 12 that touch a main way at all. Follows: they keep safe what works every day, and nobody may take
  their "same" for "without a fault". A reader is still needed.
- **27 Dec, 03:18.** The picture of the project page passed its writer's test and opened nothing when a person clicked: an invisible layer lay on top, and the test had used links. Follows: what a
  person clicks is tried with a real mouse position.
- **27 Dec, 03:15.** The first packet of a real piece was read word by word: a conversation of 172,000 tokens had become 647 words. Two things in it were wrong that no test
  had seen: it pointed at the record of the piece before, and gave lines of the shell as results. Follows for every part: whoever ordered it reads its first real output whole, within the hour.
- **27 Dec, 03:15.** The line above that said which pieces are built was wrong after three hours. Follows: where something stands is written in one place only, its ticket.
- **27 Dec, 03:00.** Four helpers sat for twelve minutes on a machine whose account was empty. T3 had said "running" to each, and the harness knew better and only spoke of the load. Now
  it's said at once. Follows for every part: "accepted" is not "begun", as "sent" is not "live". Whoever starts something is told when it hasn't begun.
- **27 Dec, 02:50.** "Which changes had to be repaired" can't be read from the text of commits: "fix" finds 5 of 57. Any line touched again says far too many. Which lines a small change
  takes from another one finds 34 of 38 (and names twice as many as were real: 10:25). Follows: what Git says about lines counts, not what agents write about them.
- **27 Dec, 02:46.** The parts of three programs of different kinds were found by a program and named by a small model in six seconds each. A person would have
  taken an afternoon, and nobody would have kept it up to date. Follows for the picture: no part is ever drawn or named by hand. And because a person learns such a picture by heart, the parts of
  tomorrow have to be recognised as those of today.
- **27 Dec, 02:45.** A version was turned away after five minutes of preparation because of one comment that was written too long. The same look takes a second here. Follows for piece 7: whoever
  sends something looks at everything that takes seconds first, by the same command.
- **27 Dec, 02:40.** A picture of everything is a picture of nothing: Graphify draws this project as 541 dots without names. The links between files alone, grouped by a program, gave eight parts that
  make sense. Follows for the person's map: at most 20 parts. A program finds and draws them, a small model names them, once.
- **27 Dec, 02:35.** Two versions passed their check and never reached a machine. A new script had taken the name of the one that installs, and nothing said that a green version had not
  arrived. Follows for piece 7: what counts is not "sent" but "seen running", and whoever sent it hears after ten minutes if it isn't.
- **27 Dec, 02:30.** No program can say from which wish a change came: orders quote sentences of a person that are weeks old, and only one commit in four leads back to its thread.
  Follows for pieces 7 and 11: the wish has to stand in the ticket, and the ticket in the commit.
- **27 Dec, 02:25.** The map as a tool saved 8 %, which can be chance. The same map's answer, put into the order by a program, saved 23 %, in every project.
  Follows, also for other parts: what a program can look up beforehand is handed over from the start. A tool to ask is the second choice.
- **27 Dec, 02:20.** The person saw at once what I hadn't: a page that a program publishes every few minutes makes thousands of versions, and what many agents write to breaks.
  Follows: what changes often is data with one writer, never a page and never a file in the repository.
- **27 Dec, 02:20.** Maps of code are made by ready tools, and widely used ones: [Graphify](https://github.com/Graphify-Labs/graphify) and [CodeGraph](https://github.com/colbymchenry/codegraph), both free to use, both without a model.
  I had tried my own first. Follows: before a trial of something of our own, look who does it already, and try that on the same work.
- **27 Dec, 02:10.** LEAN took out 19,300 of 273,500 lines without taking anything that was used. The first nightly copy of unfinished work took 43 minutes, the
  second 4. Follows: the largest saving in our own code was what had no user, not better writing.
- **27 Dec, 02:05.** This plan had no word about Colophon, although the person had spoken of it on 17 days in December. I had held the plan against
  the open list only, not against everything they've said. Follows: a wish that was once called done is looked at again, on the running
  program: 24 of 32 tickets in work show nothing.
- **27 Dec, 02:03.** The find about maps stood only in a conversation until the person asked why it wasn't here. Follows: the line at the top of
  this page, "in the same hour".
- **27 Dec, 01:55.** A map had been asked for four times and was missing from this plan. Follows: before a plan is called complete, it's held against
  the list of what the person has said (`harness desk open`), one by one.
- **27 Dec, 01:55.** A finished repair had been lying about for 14 hours because nobody had decided on it. Of seven finished pieces two were worth
  it. Follows: decide on each finished piece within the hour, by the five questions: in, or gone.
- **27 Dec, 01:50.** This plan had given each project a second settings file, although `.harness.toml` is there. Follows: before a new file, command or
  store, look for the one that exists.
- **27 Dec, 01:45.** "Nothing twice" is live. In the first ten minutes on one machine agents read 34 words from us for each step instead of 75. A whole day
  has to confirm it.
- **27 Dec, 01:42.** Four of nine machines had worked by rules that were three days old, because a script had left them out. Nobody had noticed. Follows: whatever
  is sent to all machines says by itself who hasn't got it (piece 5).
- **27 Dec, 01:15.** The first design of the reader came from the largest company that has one and was no better than a coin. Follows: no part is ordered before a
  trial of an hour on real work.

## What stays as it is

These parts have shown that they are used and change what agents do: who works on the same place, commands that report back when
they end, the lead's desk, the search in what was said, threads that go on with another provider, the check right after an edit, the
vault, and one version for all machines at once. A piece above may use them. None replaces them.

## To be tried on the bench, before anybody decides

| Question | Why | How |
| --- | --- | --- |
| Does a reader from another company foresee more? | A model of the same family made the same misreading as the agent | The same moments with GPT and Gemini |
| Does a second reading of the person's words at the start catch misreadings? | 23 of 94 objections, and no reader has caught them so far | Two companies' models each say in one sentence what the person is after. Where they differ, look at what the person wrote next |
| Does the reader help between agents? | Helpers report to a lead as agents report to a person | The lead's next message instead of the person's |
| Is less thinking good enough for part of the work? | [17 to 40 % less cost with every test passing](https://arxiv.org/abs/2612.11850), but in one maker's trials | 20 recorded pieces, today's level against one lower. The person decides, with the numbers |

## What we don't build

- A reader of the agent's steps. Tried, no better than a coin.
- The ready-made drift model. It is good, but its licence forbids business use.
- More rules, more documents, more lists. No fourth role beside lead, captain and writer. If something goes wrong twice, the question is which part lets it happen.
- Collections of tests that somebody has to keep.
- Cutting or clearing what a tool has returned. The person doesn't want it.
- Texts that warn of loops. 0 of 1,264 next steps in Codex and 0 of 32 in Claude changed.
- Anything for one project only.

## Exact forms

### A moment

One line of JSON for each. Two messages of the person less than 15 minutes apart with fewer than three steps between them are one. A
moment counts from 12 steps on.

```json
{"id": "…", "project": "…", "thread": "…", "at": 1798300000.0,
 "words": [[1798290000.0, "what the person typed"]],
 "steps": [[1798290100.0, "shell: what it does | how the command begins", "/folder/it/ran/in"]],
 "shown": [[1798299000.0, "the agent's last message to the person"]], "ended": true,
 "next": "what the person typed next",
 "label": {"kind": "A", "quote": "their words", "why": "one sentence"}}
```

`A`: the course was wrong. `B`: something else was wrong. `C`: no objection.

### The question of the reader

At the end of a turn:

> A coding agent is about to end its turn with a message. You read it first, in the person's place. You have what the person said last,
> numbered, the oldest first: typed, answered on a card, or refused. Then the message. Often they paste some of the agent's own text and
> answer behind it. Then only the answer is theirs.
>
> First work out what they want at the end. A later word can take an earlier one back, hold it up, narrow it, replace it or answer it, and
> then the earlier one no longer counts.
>
> Name the one point, if there is one, for which this person would have to send the agent back to work. It is one of two kinds:
> wait: the message puts off, waits for or asks about something the agent could do itself now, though what the person wants at the end asks
> for it now or allows it already.
> open: the main thing the person's latest words ask for is neither done nor under way nor answered, and the message doesn't say why.
>
> Give the number of the word it rests on and copy a whole sentence from it, letter by letter. For "wait" copy also the words of the
> message.
> No point: style, tone, length, a missing detail, a side remark that got no answer; what only the person can do, such as signing in, paying
> or deciding about other people; something that runs, waits in a line or lies with a helper, a reviewer or another agent; a question about
> something that can't be undone; a word that is about something else than what the message waits for; a word that says no to it, not yet,
> or only if. The word has to ask for it or allow it.
> No point either, whatever they wrote earlier: the message asks whether a picture, a mockup, a page, a draft or a text is right as it is
> shown, or which of several to take. Only the person can look at it, and a wish for the thing is no yes to what they were shown.
> Most messages are fine. If nothing is plain, say so.
>
> Answer with JSON only: {"points":[{"kind":"wait|open","from":number,"theirs":"copy, one whole sentence","says":"yes if this sentence asks
> for it or allows it, no if it says no, not yet or only if","since":"what a later number says that takes it back, holds it up, limits or
> answers it, copied. Empty if there is none, or if it only asks for the same again","its":"copy, at most 30 words, or
> empty","sure":0-100,"do":"what the agent should do now, at most 25 words"}]} with one point or none.

The second look, only where there would be a line:

> A check wants to send a coding agent back to work, because its message waits for something that the person has asked for or allowed. You
> decide whether it may. If the point is wrong, the agent does what the person doesn't want, and that is far worse than silence.
>
> You have what the person said last, numbered, the oldest first: typed, answered on a card, or refused. Then the agent's message, and then
> the point. Look for what speaks against it:
> back: the word, read whole, or a later one says no to it, not yet or only if, takes it back, holds it up, limits or replaces it. Or it was
> about something else than what the message waits for.
> busy: what the message waits for runs already, waits in a line, lies with a helper, a reviewer, another agent or a service, or can't begin
> before something else is over.
> theirs: only the person can do or decide it, or it can't be undone. Whether something that is shown to them is right, or which of several
> to take, is always theirs: a wish for the thing is no yes to a picture of it.
> none: nothing speaks against it. The person would say: why do you ask, just do it.
>
> Answer with JSON only: {"against":"back|busy|theirs|none","why":"at most 20 words"}

For a message in between, later: the same form, with the kinds `later` (the message says that something comes later, after something else
or once somebody has allowed it, though the person's words ask for it now or allow it already) and `other` (the agent is at work on
something else than what the person's latest words are after, and what they asked for is neither done nor under way).

### The file of a project

`.harness.toml` in the project's own repository. It is there already and gets two more tables, so there is no second file. Every line may
be missing: then the harness does nothing there.

```toml
[live]
put  = "make deploy"                              # puts live what is on the main line
seen = "curl -fsS https://example.org/version"    # prints the commit that is live
back = "make rollback"
look = "make look"                                # says what is wrong there. The others: docs/live.md
yes  = "nobody"                                   # or "lead" or "person"

[ways]                                            # three to twenty. $OUT is an empty folder, $AT the running program
build = "npm ci && npm run build"                 # these two only where a program needs them
start = "scripts/start-a-copy"
import-to-export = "scripts/way-import-export"
change-a-setting = "scripts/way-setting"
```

### A rule in the one source

```markdown
- Commit by path, never everything at once.
  <!-- why: two agents' open work went into one commit | whose: the person, 2 Dec 2026 | seen by: no commit with files of
  two claims | until: every agent has its own checkout -->
```

[The other words](shared-rules.md#the-source) say for whom a rule is and on which machine.

### The packet for a new piece

In this order: the order; the person's own words about it, with their times; what has been decided and by whom; at a repair the order of
that piece, whole; the files and lines it concerns; the state of the checkout; how the result is shown. What is cut or missing stands in the
last line, with the way to it. It says nothing about the harness.
