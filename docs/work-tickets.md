# Tickets

`harness work` reads tickets, puts what was found into the one where it belongs, and says who already holds something. A ticket is
created, changed and closed with `colophon issue`, and what agents do on it [shows by itself](#what-happens-shows-on-the-ticket-by-itself).

## Read a ticket: `harness work show`

`harness work show TICKET` prints the ticket as `colophon issue view TICKET` does: the text, what is done, the comments. A
[work item from before](#work-items-from-before) instead of the number shows the ticket of that item. With `--json` it is data.
`harness work context TICKET`, with nothing but the number, answers the same.

### A number that you have in hand

A ticket, a known fault, a reading, a line of a desk, something handed out, a commit or a work item from before: **ask at whichever door you are.**
`harness work show`, `tickets show`, `older`, `desk answer` and `close`, `handed` and `radar who --commit` all say what it is, what became
of it and what to call. A fault that is over says how: repaired, none, or one with another. The call that only looks ends well then, except
`radar who --commit`, which a script asks whether a commit is here. One that would change something still refuses. If nobody here knows
the number, that is said too, with the call that searches what was said. All of it is `harness_core/in_hand.py`. A new door asks there and
has no list of its own.

## Which ticket program runs

The harness runs the ticket program that is named: by `HARNESS_COLOPHON_BIN`, or by the `binary` argument
of a Python call. Only the installed release (the one `~/.local/bin/harness` points to) also looks for
`colophon` on the path. A service, a timer and a command over ssh have a shorter path than an agent, so the command itself puts behind it
what is missing, `~/.local/bin` first (`paths.look_as_an_agent`). That holds for every program that it starts, `codex` and `gh` as well.

Every other build finds no ticket program by itself: a checkout or a worktree run with `uv run harness`,
an export of a tree, a wheel in a test or CI environment. It answers as where the program is not installed.
So a test run, a probe and CI behave the same on every machine, and
none of them can reach a real ticket by accident. Such a build says so wherever it says why tickets are
offline, and `harness doctor` prints the one line that allows real tickets on purpose:

```
HARNESS_COLOPHON_BIN="$(sh -c 'command -v colophon || { echo "colophon is not on the path" >&2; false; }')" && export HARNESS_COLOPHON_BIN
```

The line names the program by its place on the path. When `colophon` is not on the path it says so, fails
and exports nothing; an alias or a shell function of that name is never taken for the program.

The installed release under a home that is not the user's finds no launcher there and needs the same line.
Which build a process is, it works out once and keeps: a process that was running before an installation
existed, or across an upgrade, keeps its answer until it ends. Only the launcher and its prefix are asked,
not the release record, and an answer that could not be worked out, because a launcher is there and cannot be
read, is not kept: the next call asks again. Where no program is found, every ticket call
says why: `colophon_not_installed` with `reason=program_not_named` and the variable's name, or with
`reason=not_on_path` in the installed release.

## When Colophon refuses a call

Every refused ticket call shows Colophon's own sentence, as `reason`: one line, at most 500 characters,
without control characters. It passes the leak screen first, with this workspace's rules, and all of it is
read before it is cut: a name the workspace protects withholds the whole answer, wherever in the answer it
stands and even where the cut would have left it out. A withheld answer is one sentence, next to the code
of the call:

```
(withheld: this workspace's leak rules do not allow Colophon's answer to be shown here, or could not check it. To read it, run the same colophon command yourself.)
```

The same sentence stands where the rules could not be read (`harness doctor` on a workspace whose rules are
broken still runs, and shows no answer) and where a command holds no rules for the workspace. The code
names the call: `colophon_issue_view_failed` is `colophon issue view KEY`, `colophon_project_list_failed`
is `colophon project list`.

A read that fails without stopping the command, such as the list of projects, is listed under `ticket_warnings` and printed with `~`. It
changes neither `ok` nor the exit status.

## The project of a folder

`harness work add` and `status` take the project from `--project`. Without it they take the one in the
[settings of the workspace](workspace-policy.md), and without that the one project whose name is the name of the folder:

```toml
[work]
project = "DEMO"
```

## Work items from before

Until 29 December 2026 the harness had work items of its own beside the tickets, with `harness work start`, `verify`, `submit`, `done`,
`sync` and `config`. Nobody used them any more: a piece begins with its thread, is handed in with [`harness desk say --ready`](desk.md), and
its ticket [tells the rest by itself](#what-happens-shows-on-the-ticket-by-itself). The old items are still readable: `harness work show ITEM`
shows one, `harness work status` those that were never closed, and `harness radar who --work ITEM` which files it had. Nothing writes to
them. What had not reached a ticket by then stays where it is and isn't sent.

## What happens shows on the ticket by itself

A person opens a ticket and sees who works on it, how far it is, what holds it up and what came out. Nobody types that, no agent gets a message for it, and
no model has a part in it. It is taken from what agents say and do anyway. It is on for every project that Colophon has. Where there is none, nothing happens.

| What happens | What the ticket shows, and when |
| --- | --- |
| A thread begins on it | In work, by whom, with the link to the conversation. At once |
| A step in the record of the piece gets its tick | The same step with the same tick. With the next change, after half an hour at the latest |
| An agent says something with `harness desk say` | What it said, what it waits for, what is next. A question or an obstacle at once, all else like a step |
| It hands in | Finished, how it was tried, what is not done, what is different from the order. At once |
| A reader has read it | Who and when, and each finding as a point. What the next verdict doesn't name again gets its tick. At once |
| A walk is published with `harness ui publish`, or the hand-in links a page | A general output follows the latest version. [`--shows KEY:OUTCOME`](walks.md#which-outcome-the-walk-shows) pins the version that showed each outcome. Only another walk naming it moves that pin |
| It runs | Live, since when and as which version. If nothing else is open there, the ticket closes |
| Somebody presses Stop on its thread | "Stopped since", by whom (its lead, a person or another agent), and the reason they gave |
| Its thread is put to rest until a day in T3 | "Rests until" that day |
| Its lead says on the desk that it waits, or answers its question so | "Rests since", and what the lead has said |
| All agents of the project are stopped at once | "Paused since", with the same sentence on each of its tickets |
| Its thread ended without a word, waits for an answer or for room | "Stands still since", and why. That is what nobody has stopped and nobody has put off, so somebody should look at it |

- **Which ticket is a thread's?** `ticket_of.py` is the one place that says so, and the packet for a new piece asks it too. An order that gives a ticket (`ticket ABC-12`, or the only one
  in its first line), the title, the record of the piece, an open work item and the branch count, and so does the title of a commit that is handed in, if it begins with the ticket (`ABC-12: what it does`). The one that spoke last wins, so a thread takes its ticket along to the
  next piece. A helper without a ticket of its own belongs to that of its lead. An order that names several gives none: then nobody is asked, and nothing is written.
- **Which ticket is a hand-in's?** The one with which the title of its commit begins, else the only one in the name that its writer gives it, else the only one in that title, else the one on which its thread
  is at that moment. It is said along with the hand-in, so nobody has to compare clocks, and its reading stands on the same one.
- **Only sentences that a person understands** go there. One with the number of a commit, a path, a command or the name of a machine is left out. Every text passes the leak screen
  last, and a private sentence becomes "One sentence is left out here, because it has something private in it".
- **One program writes,** on the one machine that has the list of private names, from what all machines have told (`ticket_writer.py`). Its words stand first in a field and end with
  `— written by itself, ` and the time. **What anybody else has written stands below, letter for letter.** It names the version that it has read. If somebody was there in between,
  Colophon refuses it, and it reads everything again.
- **People stay in charge.** A status that somebody sets after the last event stays. A step that somebody has renamed or taken off stays so, and a step that a person typed gets its tick but is never
  taken off. The objective, the reason, the title and the comments are never touched.
- **Nothing twice, nothing lost.** What is about to go out is noted first, so after a break the program finds there what has arrived. What Colophon doesn't take is tried again, after an
  hour at the latest, and whoever leads the project hears of it once.
- **A Stop holds until the thread goes on,** and then the ticket says "In work" again without anybody doing anything. T3 keeps it on the turn, also on one that had ended by itself before. That T3 ends a turn to
  send a new message is no Stop.
- **While T3 begins again** nobody can say how its threads are. Until it says so, what stands on their tickets stays.
- **How a lead puts a piece off:** with a Stop and a reason, by letting the thread rest until a day, or on the desk with
  `harness desk say "Rests until Monday: the client sends the file then" --unit NAME --to THREAD`. It wakes nobody, and counts until the thread does something again. A message in the conversation
  alone doesn't reach the ticket: most of them come from neighbours, and no word in them says for sure that a piece is put off.
- **All agents are stopped** if five of one project are stopped within 15 minutes. Whoever ended a turn by itself within three hours of that rests with them. It is over once as many have worked again as still stand,
  and then each of the others says its own reason.
- **Live** means here: a version that has the commit was seen running and stayed. `running.py` says so [for every part of the harness](readings.md#when-a-repair-is-live), and what is only on the main line
  is not live yet. Where the project doesn't say how to see what runs, it is enough that the commit is on the live line of its repository. It
  counts as well if a lead has put the piece together anew and nine tenths of the lines it added are there.

**What a person writes there reaches the agent.** A comment, an answer to a question, a changed text or a step comes into the conversation of whoever works on the ticket, as a word of that person with the
link. If it is the person whose account the machine uses, it counts like a word in the conversation itself, and that of anybody else as a colleague's. It took 7.5 seconds in the trial. If nobody works on it, or it hasn't arrived after ten minutes, it lies on the desk of whoever leads the project. If a person moves a ticket to a step in which it is worked on and nobody has it,
the desk says "wants ABC-12 to start now", and the lead's answer stands in the ticket. Where the project has it on, [a ticket starts its agent by itself](ticket-starts.md): a person moves it to "For an agent".

`harness tickets` shows whether something hasn't arrived, and `harness tickets show ABC-12` what the program would write there now, or that the ticket is closed and takes nothing more. `harness tickets leave ABC` leaves a whole project alone, on the
machine that writes, until `harness tickets take ABC`. It works from a checkout before the version is installed.

## What was found: `harness work add`

What somebody finds is mostly a part of a ticket that is there already. So it goes into the list of that ticket, as one more
to-do, and opens none of its own.

```
harness work add found.md                         shows up to eight tickets for each finding, and files nothing
harness work add found.md --to 1=EX-12 2=EX-40    or --to EX-12 for all
harness work add --text "One finding" --to EX-12
harness work add --from EX-91 --to EX-12          a ticket that was one too many becomes a line and is closed
```

**How a report is written, so that it can be filed.** Two forms count, and no others:

1. `### HIGH: what is wrong`, with all about it below, up to the next heading of the same or a higher level. No heading of the next
   level stands under it.
2. `- LOW: what is wrong` in a list that isn't indented. All its entries have a weight, or none.
3. The weights are CRITICAL, HIGH, MEDIUM and LOW. Each finding has one, also the small ones, at its beginning. Only what is still
   open begins with a weight: write what is closed or was only checked without one.
4. A weight anywhere else in a heading, at the beginning of a line, or behind `Severity:` or `Priority:` is refused with its line,
   and then nothing of the file is written. Write that place anew.
5. All other text, tables too, is left out and named. For one finding without a file: `--text`.

- The order comes from the words only. On 506 real tickets the right one was among the eight for 84%, and for 75% where they had
  no names yet. If none of the eight fits, `--to` takes any other open ticket. Only if there is none, open a new one.
- The first sentence becomes the line, and the whole text is kept as its note. The same words in the same ticket are the same
  line, so a second try files nothing twice and names what is there already.
- **All is checked before anything is written.** One finding with a secret or with the path of a home folder stops the whole file.
  So does a ticket that is closed, isn't there or is a subject, and a finding with two tickets.
- **A ticket becomes a line only if it is nothing but its text.** Its priority, labels, dates and own fields go into the note.
  Anything else is refused with its name, before anything is written: comments, links, a list, tickets below it, somebody else who
  watches or works on it, and also a field that is missing or that this version doesn't know. The line has its number at the end
  (`· EX-91`), and the ticket is closed as "won't do" with a comment that says where it went.
- If Colophon stops in the middle, the command says what is written, where it stopped and what it hasn't begun. The same command
  goes on from there. There is no queue.

After `colophon issue create`, and after `create_issues` of Colophon's MCP server, a hook tells Claude which number is new, and
that `--from` with it puts the ticket where it belongs. It asks Colophon which number in the answer was opened during that call, and
says nothing if it isn't sure, or if the command also asks Colophon for something else. It is the hook of `harness compact`, because
no other runs after each shell command. It only informs. Codex is not told, and neither is anybody whose command doesn't print the
number.
