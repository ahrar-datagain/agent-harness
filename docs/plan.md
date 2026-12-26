# The plan: a harness that fits any project and looks after itself

This page is enough to build from. You need no conversation and no memory for it.

- **Take a piece:** each one below has a ticket. `harness work start --ticket KEY` binds it to you.
- **State stands in the tickets,** never here. This page says what, why, where and how we see that it helps.
- **When a trial changes a number or a decision here,** change the line in the same commit.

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
| Parallel helpers bring 1 to 5 points for up to 3.8 times the cost. A conversation begun anew gets on faster than one that goes on | [Parallel subagents](https://arxiv.org/abs/2611.33893) |
| Rule files triple in size, because nobody knows any more why a rule is there. With the reason beside each rule that stops | [1,867 repositories](https://arxiv.org/abs/2608.11095) |
| A harness improved on one set of tasks gets worse on others. Keep a change only if it helps on tasks it wasn't made from | [TransHarness](https://arxiv.org/abs/2611.33757) |
| A loop that collects failures, proposes small changes and keeps only what passes a comparison improved the harness in all nine trials, on unseen tasks too | [Self-Harness](https://arxiv.org/abs/2606.09498) |
| 56 % of first messages leave something out, and half of that could be found in the project | [Instructions Are Evidence](https://arxiv.org/abs/2610.17757) |

### Measured here, on 27 December 2026

From recorded sessions of five projects: 432 times a person wrote again after an agent had worked.

- **In 94 of them (22 %) the person said that the agent had gone wrong.** 60 more objected to something else. By project it was
  between 11 and 28 %.
- **About what:** an earlier word ignored 25, misread 23, waits or asks although it could go on 22, did what nobody asked for
  13, right goal but wrong way 11.
- **A reader of the steps is worth nothing.** It got the person's words and a list of all steps. The small model raised the
  alarm in 22 of 40 cases with an objection and in 22 of 45 without. The middle one hardly ever did, in 0 of 40 and 2 of 45. More
  facts and a better order of questions didn't help. Don't build it again.
- **A reader of the last message works.** It compares the message at the end of a turn with the person's words and may raise
  only what it can prove with an exact copy from both. In 19 of 45 cases with an objection it had raised what the person then had
  to bring up themselves (Opus 5.6). Of all its 93 points that is true of 39, and 4 were shown to be wrong. Of 34 points that the
  lead read by hand, about three of four were right. One reading is 4,700 tokens in, 350 out, 6 seconds.

| Model for the reader, thinking low | Cases with an objection it had raised before | Points the person came back to | Shown wrong |
| --- | --- | --- | --- |
| Opus 5.6 | 19 of 45 | 39 of 93 | 4 |
| Sonnet 5.6 | 12 of 45 | 34 of 73 | 2 |
| Haiku 5.5 | 12 of 45 | 26 of 76 | 5 |

From ten finished pieces of one project, followed from the wish to the end:

- In 51 % of the time nobody worked on the piece. Finished work waited 55 of 112 hours for a big release, although a release takes
  20 minutes with 1 change or 200.
- 76 % of the tokens came after "it's finished". Repairs made 93 of 273 faults. After the second "no" it was cheaper to cut.
- An agent reads about 380,000 tokens for one step.

From the harness itself: on one day it put about 5 million words into conversations on two machines, half of them one list that
changed nothing. 11,000 lines had no user.

## The pieces

Order: 1 and 2 first, because all others are measured with them. 3 to 7 don't depend on each other. 8 needs a trial before
anything is built. 9 needs 1 to 3.

### 1. The bench: every change is tried on real work first

**For what:** nobody can say today whether a change of the harness helps. With this, each one is tried on moments that really
happened, in projects it wasn't made for, before anybody gets it.

**What gets built:** `harness bench` with three calls.

- `collect` makes moments from the recorded conversations on this machine, of all projects and providers. A moment is: what the
  person had said until then, the agent's steps since (one line each), the agent's last message, and what the person wrote next.
- `label` has a strong model say once for each moment what the next words mean: the course was wrong, something else was wrong, or
  no objection. 1,700 tokens each.
- `try NAME` runs a part on the same moments, old against new: at least 90, from at least three projects, half of them with an
  objection. It prints for each project what was foreseen, what the person came back to, what was wrong, tokens and seconds.

**The rule for keeping a change:** better in at least two projects, worse in none, and never judged on the project it came from.

**Where:** `harness_core/bench/` and `harness_cli/bench.py`. What the person typed comes from `shared_words.py`, which already knows
it for all machines. Moments stay in the private state folder with owner-only rights. They never go into a repository, a ticket or
a page. They go only to a provider whose agents already had that conversation.

**What is there:** the trial of 27 December, six small programs. Their place is in the ticket.

**How we see that it helps:** no part goes out any more without a line that says what it did on the bench.

**When it goes:** when providers offer the same for a person's own sessions.

### 2. The reader at the end of a turn

**For what:** the person no longer has to say "do it", "you didn't answer me" or "I told you before". Somebody notices it first.

**What gets built:** when an agent ends its turn in a thread to which a person has written in the last 24 hours, a fresh model
reads the message before the turn ends.

- *It gets:* the person's last ten messages (at most 9,000 characters); up to eight older ones on the same subject, from any thread;
  where the steps went, in shares, and the last twelve; the message. Never the agent's thoughts.
- *It may raise two points at most,* each of one kind: **waits** for or asks about something the agent could do itself now; **open**,
  asked for and neither answered nor done; **against** an earlier word that still holds; **beside**, much work on something else while
  what was asked isn't finished.
- *The program checks each point:* both copies must stand in the texts letter by letter. It drops what is less than 60 % sure, what
  was raised in this thread before, and what only the person can do, such as signing in or paying.
- *The agent gets one line and goes on in the same turn:* "They wrote: '…'. Your message says: '…'. Do it now, or say in one
  sentence why not." Once in a turn, never twice. The person sees nothing of the reader.
- *If the reader doesn't answer within 20 seconds,* has no room or is offline, the turn ends as it would today.

**Which model:** the cheapest one that is as good on the bench as the best. Another company's model than the agent's, if one has
room, because a model of the same family makes the same misreadings. `roster` knows both.

**Where:** a new `harness_core/reader.py`, asked by the listener on `Stop` for all three providers
([listener.md](listener.md#what-is-asked-when)). Each reading is one row with its cost, for pieces 1 and 3.

**How we see that it helps:** after 200 turn ends, at least half of the points led to something being done, fewer than 5 % were wrong
by what the person wrote later, and objections fall below 22 in 100.

**When it goes:** if after 500 readings the objections haven't fallen in at least three projects.

**Not part of it:** no reading of steps while the agent works (tried, see above), no blocking of tools, no report to the person.

### 3. Three numbers for each project

**For what:** the person sees in one line whether it's getting better, and we stop guessing.

**What gets built:** once a night, on each machine, by a program:

1. of 100 answers of the person, how many say that the agent went wrong (the labels of piece 1),
2. tokens for one finished piece,
3. hours from the wish to the moment when people can use it, the middle value.

For each project and each version of the harness. If one number is a fifth worse on two days in a row after a version, the lead gets
one line with the name of the version and what was in it. `harness numbers` shows them, and the board has one line.

**Where:** `harness_core/numbers.py`. Tokens come from the providers' own records, wishes from `words.py`, "live" from piece 7 or from the
ticket. A project that says nothing about "live" gets two numbers.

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

**For what:** rules stop piling up and contradicting each other. Agents in one project no longer read about another.

**What gets built:**

- *First:* the lines about one project leave the general rules and go into that project's own file.
- *One source* for the general rules. Under each rule stands, for people and programs only: why, whose word it was and when, by
  what one sees that it's kept, and until when. A program writes each provider's file from it, without these notes, for all
  machines.
- *Each night* the program looks through the rules: one that names a program or file that is gone, one whose reason is gone, one that names
  a single project, two that say opposite things, one whose case hasn't come up in 30 days. It takes the rule out, keeps it in
  an archive, and tells the lead in one line. One command brings it back. A rule that the person gave themselves it only names to
  the lead: their word ends with their word.
- *The same question for the parts of the harness:* would it change with the project? Then it reads that from the project, and does
  nothing where there is nothing. Migration numbers, for instance, only where a project has migrations.

**Where:** two scripts that already write the rules for all providers and machines. They lie outside this repository and come into
it with this piece ([shared-rules.md](shared-rules.md)). For parts: their own module.

**How we see that it helps:** no project's name in the general rules; fewer lines after 30 days than today; no more objections of the
kind "an earlier word ignored" than before.

**When it goes:** when providers keep the reason with a rule themselves.

### 6. A new piece of work begins with a small conversation

**For what:** the largest part of all tokens. Reading 380,000 tokens for one step is the bill.

**What gets built:** when a lead gives a new piece to an agent whose conversation is longer than 100,000 tokens, the harness begins it
anew in the same thread and hands over a packet: the order, the person's own words about it, the files and lines it concerns, what
has been decided, the state of the checkout. Nobody has to order it, and no rule mentions it. After a piece is live, its
conversation is closed.

**Never:** in a thread to which a person writes themselves, in the middle of a piece, or by taking something out of a running
conversation. The limits for summing up stay as the person has set them.

**Where:** T3 can begin anew in the same thread (`freshContext` when a message is sent). The packet is `harness work context` and
`harness work handoff` in one. The place where orders pass is the one that already adds lessons to an order.

**How we see that it helps:** tokens for one finished piece fall by a third, and not more pieces come back with a "no" than before. First
20 pieces with it and 20 without, in at least three projects.

**When it goes:** if pieces come back more often.

### 7. Finished means live

**For what:** a wish of the person is in use hours earlier. Finished work waited longer than it took to make.

**What gets built:** each project says in one small file how it goes live, how one sees that it runs, how to go back, and who has to say
yes: nobody, the lead or the person. As soon as a piece has the reader's yes and its checks, the harness puts live whatever is ready. If
one release is running, the next one follows it. There are no fixed hours and no collecting. Where a person has to decide, they
get one question, once.

After the second "no" for a piece the harness proposes the cut: the smallest useful part goes live, the rest becomes a new piece.
After the yes nothing is added to a piece.

**Where:** our own versions already go out like this: checked, then on all machines within minutes. The same steps, with the project's own
commands instead of ours. `readings.py` knows the yes and the "no".

**How we see that it helps:** hours between the yes and live fall below 1. In the six pieces that were followed to the end it was 9 on
average.

**When it goes:** if a project's own pipeline does it. Then it only watches.

### 8. Old beside new, as a guard for what already works

**For what:** what worked yesterday still works tomorrow, without a collection of tests that has to be kept, run and repaired.

**How work is proven, in any project:**

1. The agent shows its change once on the running program. A small check it writes for that is thrown away afterwards.
2. One fresh reader sees the request and the change, once, while it goes to the test site.
3. What existed before is guarded by comparing old and new on real use.
4. Nothing is collected.

**What gets built, after the trial:** the harness keeps what was really used in a project: commands that agents ran as proof, requests to
the test site, files that went in and came out. Before a release both versions get the same, and what differs without a ticket that
explains it goes to the writer. The project's file from piece 7 names the doors: how to start it, its address, where files go in and
out. No model reads anything unless something differs.

**What we know:** one project was compared like this, with 13,166 requests and 28 real files in. 28 of 471 kinds of requests differed, and
all 54 files that came out were the same. Of 273 known faults it would have shown 3 for certain and 15 at best. So it guards old things
and replaces no reader.

**Trial first:** two other projects of another kind, a day of real use each. Build it only if it finds something in both that the
reader had missed.

### 9. The harness improves itself

**For what:** it gets better without orders from the person, and smaller where it can.

**What gets built:** a nightly run, small and alone:

1. Take the day's objections from all projects and group them by cause.
2. Take the largest group that occurs in at least two projects.
3. Propose **one** change: a sentence, a question of the reader, or a part that goes.
4. Try it on the bench, on projects it doesn't come from.
5. Passed: it goes out as a version by itself, with one line to the lead. Not passed: thrown away, and noted as tried, so that
   nobody tries it again.

Once a week the same backwards: one part is switched off on the bench or on one machine. If no number changes, it's removed.

**Where:** `harness_core/improve.py`, on top of 1 to 3. The way out is the usual one for versions, with all its checks.

**How we see that it helps:** in 30 days at least three changes that passed, and the harness has fewer lines than before.

**When it goes:** if in 60 days nothing it proposed has passed.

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
| Which of our conversations are read again at full price? | [Four such faults halved the cost at one maker](https://arxiv.org/abs/2612.11850) when repaired | Compare what a turn begins with and what the last one ended with, in the providers' own records |

## What we don't build

- A reader of the agent's steps. Tried, no better than a coin.
- The ready-made drift model. It is good, but its licence forbids business use.
- More rules, more roles, more documents, more lists. If something goes wrong twice, the question is which part lets it happen.
- Collections of tests that somebody has to keep.
- Anything for one project only.
