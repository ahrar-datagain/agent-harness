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
| 74 of our own faults are about something that couldn't be read. In 40 it was taken for "there is none", in 34 it stopped or hid everything beside it | Change the interface, not each place |
| 51,400 lines on 14 December, 207,500 on the 29th | What nobody uses goes |
| 35 of the 42 open notices on the lead's desk no longer held | What a program says, it also takes back |

## How we work since then

1. **Look at the real thing first:** the page, the program, the record of what people and agents did. A case that never happened here and that no ordinary
   day brings holds nothing up and gets no repair.
2. **A mistake that a program can see becomes a check,** not a sentence in a rule file and not one more thing for a reader to think of. A check counts if it
   is red on the version before the repair and green on the one after it. If a pattern can't see the mistake, change the interface so that it can't be made.
3. **Two readings at most.** After the second no, whatever nobody objects to goes out. The rest is cut smaller or dropped.
4. **Better than the live version is good enough.** It goes out at once, and comes back by itself if it is worse.
5. **Small.** A piece is under 300 new lines and live within a day. If it can't be, it is several pieces.
6. **People judge a change by what they see:** what was asked for, before and now, the main ways, the time from the wish to use. Nobody has to read the code.

This follows how Lauren Tan's team works, in [Tan's talk](https://ai.engineer/code/2026/talks/lauren-tan) and [their published tools](https://github.com/cursor/plugins),
Stripe's [one-shot agents](https://stripe.dev/blog/minions-stripes-one-shot-end-to-end-coding-agents-part-2), and [KNighter](https://arxiv.org/abs/2503.09002), where a model turned past
repairs into checks: 37 of 61 repairs gave a valid one, and those found 92 new faults. About a third of its reports were wrong, so every check is tried on real repairs first.

## Five questions for every part

A part stays only if all five have an answer. A new one isn't merged without them.

1. **Does it work unchanged in any project?** What would change with the project belongs into the project's own files.
2. **What does the person notice of it?** "Safer" and "tidier" are no answers.
3. **Which number shows that it helps,** and what was that number before?
4. **What does it cost** in tokens, words put into conversations, and seconds?
5. **When does it go again?**

## What is being built now

| Piece | What people notice | It is done when |
| --- | --- | --- |
| **Only with a link.** A comment may stand if it has a link, speaks to a tool, or is one short line above a definition or at the top of a file, where the map reads it. Everything else is red, old ones too when somebody changes that place | No more long explanations in the code, and maps that read well | Nobody can commit a new one, and the old ones are out |
| **Mistakes become checks.** The first rules from our own faults, and one call with which whoever mends a fault tries a rule on the version before and after, and says of every hit whether it can really go wrong | The same mistake isn't made twice | New rules come with repairs, without anybody asking |
| **Unread is not empty.** A read from several places says what it got and what it didn't get, in a type of its own, so the type checker stops at every caller that forgets one of the two | Nothing vanishes and nothing stands still because one machine was busy | The faults of each converted reader are gone |
| **A yes puts it live.** What an independent reader has passed joins the main line and goes out by itself | No finished work waits for somebody to carry it | The minutes from the yes to live, and no change goes out after a no |
| **The page of a change.** One page for each ticket: the wish, before and now, the main ways, the time it took | A person can judge a change in a minute, on a phone too | The person has approved the look, and each release fills it |
| **Pages of today.** A project's page shows the newest map, or says since when it stands still | The page can be believed | The pages move, and one that stands still for an hour says so |
| **The guard.** A command that would certainly lose somebody's work is stopped, and a doubtful one gets a warning | Nobody loses uncommitted work to another agent | It has stopped a real loss and no ordinary command |
| **What a week delivered.** Useful changes, their time and their cost, without double counting | One can see whether it gets better | The numbers of two weeks stand beside each other |
| **Known faults by one rule.** A fault is over when a live change names it, or somebody says with a reason that it is none | A list that can be believed | It has less code than today's |
| **Smaller.** What nobody uses leaves the harness | Agents find their way faster | At least 10,000 lines less |
| **The desk clears itself.** A lead sees what still holds and what they can act on | Leads begin at once | Nothing that is over stands there |

## What comes after

1. The same merge by itself for projects that work with pull requests, Colophon first.
2. The old comments of the whole repository out in one go, then the functions over 200 lines.
3. The faults that nobody ever met on a real day are closed with that reason.
4. **A model before the code, at three places** where the order of events decides and where we have been wrong before: merging by itself, a change of lead, a message
   between machines. TLA+ tries every order in seconds. For merging it found that a change could still go out after a reader's no. [Lean](https://lean-lang.org) only for calculations that
   hardly change, such as sharing a payment among invoices, and only when a project asks for it.
5. A month of ordinary use without new parts. Then others get the upgrade recommended.

## What we stopped, and why

These branches stay in Git, and nobody repairs them further. Each had several rounds without getting done, and each time the reader found the next invented case.

| Stopped | Instead |
| --- | --- |
| A new sender for project pages (HARNESS-42) and the server part only it needed. On an ordinary day it showed new work after 80 minutes, the live one after 10 | The live sender, with two small repairs |
| Known faults tracked by several signs (matter 109) | One rule, see above |
| Appointing captains, opening pages for roles, keeping a reader's plan (HARNESS-39, 43), 25,000 lines | What is live. What a lead really misses comes back as a small piece |
| Several receivers for a report (HARNESS-27), the second half of copies (35), matched coverage (28), assignment clocks (26) | What is live |

## What we don't build

- A reader of the agent's steps. Tried, no better than a coin.
- More rules, more documents, more lists. No fourth role beside lead, captain and writer. If something goes wrong twice, the question is which part lets it happen.
- Collections of tests that somebody has to keep.
- Cutting or clearing what a tool has returned. The person doesn't want it.
- Texts that warn of loops. 0 of 1,264 next steps in Codex and 0 of 32 in Claude changed.
- Anything for one project only.
- Security, backup or recovery that nobody has asked for.
