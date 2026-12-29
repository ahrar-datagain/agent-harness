# The plan: a harness that fits any project and looks after itself

This page says what gets built next and why. It is enough to start from. Where a piece stands is in its ticket or thread, never here. What we measured
earlier, what others found and how the first thirteen pieces were thought out is in [the background](plan-background.md). Read there only what you need.

## What the harness is for

A person says in a few words what they want. Agents build it, in any project, with any provider, on any machine. The harness
does only what a single agent can't do for itself:

1. see that the work is still what the person asked for,
2. keep agents out of each other's way and carry results between them,
3. bring finished work to where people use it,
4. find out whether the harness itself helps, and change or drop what doesn't.

## Where we stood on 29 December 2026

The person, after a week of work on the harness: "people are building things properly without AI slop code at supersonic speeds and here we are building
harness since a week without geniune progress". They were right. This is what the night's look at the real record found:

| Seen | So |
| --- | --- |
| 316 changes a day reached the main line on 26 December, 17 on the 28th. 61,600 new lines lay in 15 branches, one of them repaired for days | The way out comes first |
| Readers and writers spent days on invented cases of a project's page. The real page had shown the same old map for a day and a half, and nobody had looked | Look at the real thing first |
| 3,982 known faults were found by agents who read code. Nine mistakes were caught by a program | A mistake becomes a check |
| 349 readings in five days said no 138 times and brought 909 small points. Somebody held 109 grave ones against ten real days: 13 had happened. Our order to the readers said "assume that there are some until you have looked", and writers built code against each | A finding counts only if it is real |
| 74 of our own faults are about something that couldn't be read. In 40 it was taken for "there is none", in 34 it stopped or hid everything beside it | Change the interface, not each place |
| Of 285 faults that were repaired in ten days, a rule on the code could have seen 6. What came back: 40 times something unreadable told as "nothing", 17 times a number without its project or machine, 16 times one odd entry that stopped all the others | A main way in which everything an answer reads is unreadable once and odd once |
| The check for loops over rows went off 105 times in those days. It was wrong 88 times, and 89 were switched off in the same commit | Each check of our own is counted, and what is mostly wrong goes |
| 51,400 lines on 14 December, 207,500 on the 29th | What nobody uses goes |
| 35 of the 42 open notices on the lead's desk no longer held | What a program says, it also takes back |

## How we work since then

1. **Look at the real thing first:** the page, the program, the record of what people and agents did. A case that never happened here and that no ordinary
   day brings holds nothing up and gets no repair.
2. **A mistake that a program can see becomes a check,** not a sentence in a rule file and not one more thing for a reader to think of. A check counts if it
   is red on the version before the repair and green on the one after it. If a pattern can't see the mistake, change the interface so that it can't be made.
   What is mostly wrong is cut or goes: people switch it off, and the right ones with it. Where the order of events decides, the check is a model that tries every order.
3. **A finding counts only if it is real:** somebody saw it while using the change on what is really there, the records show that its situation comes up, it can't be undone,
   or it gets worse with more data. Everything else is closed and gets no line of code. The writer brings the count, and the same reader decides, never the lead. Two readings at most. After the second no,
   whatever nobody objects to goes out.
4. **Better than the live version is good enough.** With its reader's yes it joins the main line, goes out by itself, and comes back by itself if it is worse.
   Nobody carries it.
5. **Small.** A piece is under 300 new lines and live within a day. If it can't be, it is several pieces.
6. **People judge a change by what they see:** what was asked for, before and now, the main ways, the time from the wish to use. Nobody has to read the code.

This follows how Lauren Tan's team works, in [Tan's talk](https://ai.engineer/code/2026/talks/lauren-tan) and [their published tools](https://github.com/cursor/plugins). Their
[checks with TLA+ and Lean](https://github.com/cursor/plugins/blob/main/pstack/skills/create-formal-verification-skill/SKILL.md) stay with the code, and people review
[the picture drawn from them](https://github.com/cursor/plugins/blob/main/pstack/skills/statechart/SKILL.md) beside videos and screenshots. How a model stays true to the program we take from
[Specula](https://github.com/specula-org/specula), which replays real runs through it, and [Cedar](https://lean-lang.org/use-cases/cedar/). It also follows
Stripe's [one-shot agents](https://stripe.dev/blog/minions-stripes-one-shot-end-to-end-coding-agents-part-2), and [KNighter](https://arxiv.org/abs/2503.09002), where a model turned past
repairs into checks: 37 of 61 repairs gave a valid one, and those found 92 new faults. About a third of its reports were wrong, so every check is tried on real repairs first.

## Five questions for every part

A part stays only if all five have an answer. A new one isn't merged without them.

1. **Does it work unchanged in any project?** What would change with the project belongs into the project's own files.
2. **What does the person notice of it?** "Safer" and "tidier" are no answers.
3. **Which number shows that it helps,** and what was that number before?
4. **What does it cost** in tokens, words put into conversations, and seconds?
5. **When does it go again?**

## Live since 29 December

| Piece | What people notice |
| --- | --- |
| **A yes puts it live.** What an independent reader has passed joins the main line and goes out by itself | The first ones took 12 and 28 minutes from hand-in to use. Before, finished work often waited for hours after the yes, once for 20 |
| **New comments, and standalone Python strings in the harness.** Keep licences, tool directives, verified external constraints with a source link and public interface contracts | Writers hear which new lines to remove. The formatter leaves comments alone |
| **The desk clears itself.** A lead sees what still holds and what they can act on | 163 lines were 18 |
| **Known faults by one rule.** A fault is over when a live change names it, or somebody says with a reason that it is none | 109 grave ones judged on ten real days: 13 had happened |
| **Pages of today.** A project's page shows the newest map, or says since when it stands still | It can be believed |
| **Smaller.** What nobody uses left the harness | 22,600 lines less |
| **The guard.** A command that would certainly lose somebody's work is stopped | Nobody loses uncommitted work to another agent |

## What is being built now

| Piece | What people notice | It is done when |
| --- | --- | --- |
| **The reader uses it.** Who reads a change tries it beside the version before, writes down only what is real, and names what nobody needs | Finished work no longer goes back and forth, and the code gets smaller instead of larger | At most 10 of 100 findings are made up, and it sees more of what had slipped through than before |
| **The same merge for pull requests,** Colophon first | Nobody waits for somebody to merge there either | The first one has gone the whole way by itself |
| **The page of a change.** One page for each ticket: the wish, before and now, the main ways, the time it took | A person can judge a change in a minute, on a phone too | The person approved the look on 29 December. Each release fills it by itself |
| **Every order tried.** Where the order of events decides, a small model tries every order (TLA+). It stays with the code, runs by itself after a change, and draws what a person sees. First: from handed in to live, what is handed out comes back once, and the switch of an account | Nothing refused goes live, nothing finished stands still, and nobody waits for news that has long been there | Each model has found past faults with their repairs taken out, and our last ten days are steps of it |
| **A rule proven.** When a reader's no ends, for every case there can be (Lean) | The same | The proven rule and the program give the same answer to every real reading, and the shorter of the two stays |
| **Unreadable once, odd once.** A main way finds out what an answer reads and takes it away | Nothing vanishes and nothing stands still because one machine was busy | It takes under 30 seconds and 150 lines. In the trial it found 4 of 16 old faults, and about 15 in the live version that nobody knew |
| **Old comments and docstrings.** Remove explanations and fix what they excuse | Names, smaller functions and types show what the code does | None is left that the rule would refuse |
| **A long conversation begins anew** when its next repair comes, with the order and the findings | A repair costs less | After a day: how often, how many steps to the first edit, and whether such pieces come back more often |
| **What a week delivered.** Useful changes, their time from the wish to use, and their cost | One can see whether it gets better | The numbers of two weeks stand beside each other |

## What comes after

1. Code that is only there for cases nobody has ever had.
2. More models, once the first ones have found something, and only for a promise that has been broken before.
3. A month of ordinary use without new parts. Then others get the upgrade recommended.

## What we stopped, and why

These branches stay in Git, and nobody repairs them further. Each had several rounds without getting done, and each time the reader found the next invented case.

| Stopped | Instead |
| --- | --- |
| A new sender for project pages (HARNESS-42) and the server part only it needed. On an ordinary day it showed new work after 80 minutes, the live one after 10 | The live sender, with two small repairs |
| Known faults tracked by several signs (matter 109) | One rule, see above |
| Appointing captains, opening pages for roles, keeping a reader's plan (HARNESS-39, 43), 25,000 lines | What is live. What a lead really misses comes back as a small piece |
| A yes that overtakes a no by clocks and messages, five readings, each found another way | The way of a verdict is tried in every order by a model first |
| Guessing from a report in which project its faults lie, 34 lines for 8 faults in three days | A reader starts in the project whose code it reads |
| Several receivers for a report (HARNESS-27), the second half of copies (35), matched coverage (28), assignment clocks (26) | What is live |

## What we don't build

- A reader of the agent's steps. Tried, no better than a coin.
- More rules, more documents, more lists. No fourth role beside lead, captain and writer. If something goes wrong twice, the question is which part lets it happen.
- Collections of tests that somebody has to keep.
- Cutting or clearing what a tool has returned. The person doesn't want it.
- Texts that warn of loops. 0 of 1,264 next steps in Codex and 0 of 32 in Claude changed.
- Anything for one project only.
- Security, backup or recovery that nobody has asked for.
