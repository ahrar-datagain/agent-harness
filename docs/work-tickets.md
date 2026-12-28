# Work items and their tickets

`harness work start` makes a work item and its Colophon ticket. This page covers what a ticket can be
given, what happens when Colophon refuses a call, and how a work item that is still waiting for its ticket
is completed.

## Read a ticket: `harness work show`

`harness work show TICKET` prints the ticket as `colophon issue view TICKET` does: the text, what is done, the comments. A work item
instead of the number shows the ticket of that item, and without either it is the ticket of your own item. With `--json` it is data.
`harness work context TICKET`, with nothing but the number, answers the same.

### A number that you have in hand

A ticket, a known fault, a reading, a line of a desk, something handed out, a commit or an older work item: **ask at whichever door you are.**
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
A start is saved and waits, a close or a hand-in queues its comment and transition, and `harness work sync`
from the installed release sends them. So a test run, a probe and CI behave the same on every machine, and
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

The repository's tests add one check of their own (the root `conftest.py`). Whatever `HARNESS_COLOPHON_BIN`
held in the shell that started the tests is not passed on to a test, and a test that would run a ticket
program outside the folder pytest made for the run fails at that call.

## What a create can carry

| Flag on `harness work start` | Sent to Colophon as | Check before anything is stored or sent |
|---|---|---|
| `--type NAME` | the issue type | 1 to 80 printable characters |
| `--priority NAME` | the priority | 1 to 80 printable characters |
| `--parent KEY-1` | the parent issue | an issue key |
| `--assignee me\|EMAIL` | the assignee | 1 to 254 characters, no spaces |
| `--labels a,b` | labels | at most 50, each 1 to 64 characters, no spaces and no comma |
| `--field id=value` (repeatable) | a custom field | id `[A-Za-z][A-Za-z0-9_.-]{0,63}`; value 1 to 8,192 bytes; at most 50 fields; no id twice |

Colophon's command line reads a field value that looks like a number, `true`, `false`, `null`, a list or an
object as JSON, and anything else as text.

A value that breaks a check is refused by name and nothing is stored or sent. Every value passes the leak
screen, at start and again when it is sent. An assignee is personal data: it is stored and sent, and never
printed. Every result that holds a work item or the saved settings shows it as `(set, not shown)`, because
the mask is applied where data leaves the store, and it is taken out of Colophon's answer when a refusal
repeats it.

The bounds are constants in `colophon_tickets.py`. They are input checks: one argument to the ticket CLI
must stay well below Linux's 131,072-byte limit for a single argument, and the pending create is stored
whole in the work item's row.

Colophon's command line cannot send components, fix or affected versions, a due date, an estimate or
remaining time when it creates an issue. A type that requires one of these cannot be created from
`harness work start`; the message says which.

## Defaults for a project

```
harness work config --project DEMO --default-type Widget --default-parent DEMO-7 \
    --default-field severity=normal --default-labels triage
harness work config                      # shows the saved settings; an assignee shows as (set, not shown)
harness work config --project DEMO --clear-defaults
```

Defaults are stored with the other work settings, per project. A default set for one project is never
applied to a create in another. With a default flag, `--project` names whose defaults change; it does not
change the workspace's own project. A flag on `harness work start` wins over a default. Defaults fill what a
pending create lacks when it is sent, so setting them and running `harness work sync` completes every
pending create of that project.

Defaults also belong to one Colophon workspace: a parent, a field or a person of one workspace means
nothing in another, and is never sent there. `harness work config` saves them for the Colophon workspace
this folder's work store is bound to (its first online start or bind does that) or, before that, for the
one you are signed in to. The setting is named for both: `create_defaults:<workspace id>:<PROJECT>`. A
create takes only the defaults of the Colophon workspace it goes to; a start whose create goes to another
one says that the saved defaults were not applied.

Defaults with no Colophon workspace on them are used by no create. These are the ones saved while none was
known (not signed in, in a folder that never reached Colophon) and the ones a build from before this rule
left under `create_defaults:<PROJECT>`. `harness work config` names their projects under
`create_defaults_not_used`, and it and `harness work start` say the same sentence, with the command to run
and none of the saved values:

```
The create defaults saved for DEMO have no Colophon workspace on them, so no create uses them. Save them again while signed in to Colophon (`colophon login`): harness work config --project DEMO --default-type <name> --default-parent <KEY>
```

Any save for that project while a Colophon workspace is known takes them along, also a save of the values
that are already there, and says once that it did. `--clear-defaults` removes every default the project has
in this folder, whatever Colophon workspace is on it.

A checkout build from before this rule reads only `create_defaults:<PROJECT>` and uses it for every create
of that project, wherever the create goes. It does not see a default this build saved for a workspace, so
it sends without it. The installed release before this one has no defaults and applies none of these
settings; its `harness work config` prints them as they are stored, an assignee included.

## Before the create

When `harness work start` is about to create a ticket online it reads the project's configuration once
(`colophon project export KEY`). If the issue type requires something the command was not given, the create
is not attempted, nothing is stored, the exit status is 1, and each missing name is listed with the flag
that supplies it and, for a choice field, up to 12 of its option ids. If the configuration cannot be read,
a warning says why and the create goes ahead: Colophon decides.

The result says what the check did, as `field_check.state`: `checked`; `not_needed` (nothing was sent);
`unreadable` (the read was refused, with its code); or `skipped`, with the reason. A skipped check is also
printed as a note.

When the project key is already known (from `--project`, `.harness.toml` or the saved setting) the project
list is not read, so a configured workspace still runs three ticket processes: sign-in, configuration,
create.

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

- `harness work sync`: each `errors` line has a matching entry in `error_details` (`scope`, `op`, `code`,
  `reason`, `hints`). In text the reason and each hint follow the `!` line.
- `harness work submit`, `done`: the reason is printed, and under `--json` an object with
  `ok: false`, `action`, `code`, `reason` and `hints`. The exit status is 1, as before.
- `harness work start`: a create that Colophon refuses exits 1 and prints the reason and the command that
  completes the item. The work item is saved as `[pending-sync]`; under `--json` the result has `ok: false`
  and `create_failure` (`code`, `reason`, `hints`). A failure before anything was sent (a bad flag, a leak,
  a missing required field) saves nothing and prints an object with `ok: false`, `action`, `code`, `reason`
  and `hints`.
- A read that fails without stopping the command (a status refresh, a project list, a ticket read before a
  transition) is listed under `ticket_warnings` and printed with `~`. It does not change `ok` or the exit
  status.

## A work item that is waiting for its ticket

A work item whose create has not succeeded is `[pending-sync]` and has an id that starts with `LOCAL-`.
`harness work sync` sends its create again. One command changes what that create will send:

```
harness work start --work LOCAL-fix-login-1a2b3c4d --type Widget --field severity=high --parent DEMO-7
harness work sync
```

It adds to the pending create and never makes a second work item. The create keeps its idempotency key:
the key comes from the work item's id and the operation's id, and neither changes. It takes every flag a
create can carry, and so every flag a hint names. `--description` replaces the description the create holds.
`--project` is for an item that was saved without a project; for an item that has another one the command
ends with `work_item_has_project` and changes nothing. With `--ticket` the ticket decides the project.

Running `harness work start "<the same title>"` again does the same thing: it finds the saved item, sends
nothing, adds what was given (flags, a description, a project for an item that has none) to the pending
create, and says so. The caller is recognised under every ID it is known by (a host thread and its native
session are one caller), so starting again under the other ID still finds the item. For separate work, start it
under a different title.

A repeated start writes only while the create still waits. If the ticket was made in the meantime, a start that
gives something, files included, ends with `work_no_pending_create` and the ticket's key, and saves nothing. One
that gives nothing changes nothing, names the ticket and exits 0. If another thread has taken the item over by
then, it says so with the command that takes it back, and exits 1. Under `--json` both carry `not_started`.

A project named for a start without `--ticket` has to be a project key: a letter, then letters and digits, in
either case. Anything else ends with `invalid_project_key` before anything is read, stored or sent.

The completion command acts for the item's owner. Anyone else, such as a lead completing a writer's item,
adds `--allow-cross-thread`; the item's event records who did it. When `harness work sync` is run by someone
other than the owner, the command it prints already carries that option.

### One key for one work item

The online attempt at `harness work start` and every later replay use the same key. If Colophon does not
answer in time, the work item is saved as pending with a warning that the ticket may already exist;
`harness work sync` then repeats the same request under the same key and Colophon answers with the ticket
it made the first time.

The key of an online start is made from the project, the title and the minute, and it is recorded with
the create. Nothing is saved before Colophon has answered, so a start whose process ends first (a crash,
or a caller's time limit while Colophon is still answering) leaves no work item behind. Run again within
the same minute of the clock, it is the same request, and Colophon answers it with the first ticket. Two starts of one
title in one project in one minute are therefore one ticket. If they are not the same request (another
owner, or other flags), Colophon refuses the second: that start ends with `colophon_create_failed`,
nothing created and nothing saved, and says to bind the ticket the other start made
(`harness work start --ticket <KEY>`) or, for separate work, to start again in a minute. After the minute,
a repeated start whose first attempt saved nothing is a new request and can make a second ticket. A
create that was queued while offline has no recorded key; it is sent under a key made from its work item.

Once a create has been sent, the work item is saved whatever the answer, because only its key makes a
retry safe. That includes a command interrupted while the create is out, or one that ends with an error
of another kind. Such a command has no result to print, so before it stops it writes one line to standard
error, `warning work_item_saved_before_stop id=<work item>`, which says that the create may have reached
Colophon and that `harness work sync` settles it under the same key.

### What the key guarantees, and for how long

A close can be complete here while its move or comment is waiting for the ticket service.
Each new close comment includes a short reference such as `Ref 3f9a2c7b1d04`.
Run `harness work sync` with the same account and program. For up to 12 hours it can
repeat the original request, including the version read before a move.

**A late close never undoes a move that somebody made after it, and a comment
never becomes a move.** When replay is unavailable, sync looks for the exact
comment. For an older close without a reference, the comment must also have a
usable date at least as recent as the close. After 15 minutes without a match,
sync can make a fresh request if the original ticket version still holds.
If the ticket is already at the requested destination, sync sends only the missing comment.

Any status change since the close stops a late move, whoever made the change.
That includes a pause and forward progress. A new ticket's initial status,
comments, links and decisions do not count as moves. Sync checks up to 200
history entries, back to the original version or, for an offline close, its
time. A failed history read is retried on the next sync, while a gap requires a decision.
If the local clock is ahead of the service, a move made during that time difference
can appear to predate an offline close. A comment can appear twice if somebody
deleted the first one or the original request arrived very late.

If the ticket has moved, inspect its current status. Move it by hand and settle
the old request, or settle that request and close the item again to ask for a
fresh move. The item owner can
run `harness work sync --settle 3f9a2c7b1d04 --note "Checked the reopen"` using the
reference shown for that operation. This records who decided, when and why, and stops
further retries of just that operation. It sends nothing and cannot recall an in-flight call.
The notice names the owning thread. To settle on its behalf, add
`--allow-cross-thread` to that command. The override is recorded and ownership stays
with the original thread.
Run `harness work sync` again for any remaining work.

An older build such as `6731eaba` can report `OK (synced=0, refreshed=0)` while leaving
the new close and everything behind it on that item for a newer build to continue.
After upgrading, run `harness work sync` only with the new build because an older
build can still send its own queued moves over a later status change.

Facts about the Colophon server, read on 2026-12-21:

- the same key with the same request returns the first answer;
- the same key with a changed request is refused;
- a refused request stores nothing, so the corrected request runs under the same key;
- answers are kept for 7 days (`IDEMPOTENCY_KEY_DAYS` in `colophon_tickets.py`; a server can be configured
  differently).

So two cases need a decision from a person or agent, and `harness work sync` reports them instead of
guessing:

1. **The pending create was changed after an attempt that Colophon accepted**, or another start of the
   same title in the same project and minute came first. Colophon refuses the key. The message says an
   earlier attempt probably created the ticket. Find it and bind it:
   `harness work start --work LOCAL-… --ticket DEMO-41`. If that ticket is other work that only shares
   the title, confirm a ticket of its own: `harness work start --work LOCAL-… --new-ticket`.
2. **The create may have been sent more than 6 days ago** (7 days less a day's margin). It is not sent,
   and the rest of the page is still synced. Either bind the ticket that exists, as above, or confirm that
   a new one should be made: `harness work start --work LOCAL-… --new-ticket`, which gives the create a
   new key.

For a create that carries fields, the harness records the moment just before it first sends it, so a
process that stops mid-send cannot leave a sent create looking unsent. A plain create can also be sent by
an older harness build that records nothing, so its own age is used. Adding a field, a parent, an
assignee or labels to a plain create that is still pending does not start those days again: the create
keeps its key and its own age. Only `--new-ticket` does, because it gives the create a new key.

## Whose work item it is

A command that names a work item acts for the item's owner. The owner is known under every ID recorded for
it: a host thread and its native session are one owner, whichever of the two the command runs under.

Anyone else adds `--allow-cross-thread`, on purpose. Without it the command ends with
`work_item_thread_mismatch` and prints the command to run, with its action and the work item and nothing
else that was typed:

```
This work item belongs to another thread. To act on it on purpose, run the same command with --allow-cross-thread.
  harness work submit DEMO-41 --allow-cross-thread
  Keep the other options of the command you ran.
```

The action in that command is the one the command line parsed. Under `--json` the same is one object with
`ok`, `code`, `hint` and `command`, for every one of the four actions. The error line itself goes to
standard error, as for any other refusal.

The option is taken by `work start --work`, `work verify`, `work submit` and `work done`. It lets
a caller who is not an owner do what the owner can, and each change is recorded.

**The record.** Whenever a caller who is not an owner changes an item that has one, the item's history gets
one `cross_thread` event for that command, with `command`, `by` (the caller's ID) and `override`: `true`
when the option was passed, `false` where none is asked for (a closed item, below, or an item started again
from its ticket). The record follows the change, not the option: a hand-in that stops after it has changed
the item is recorded, an owner who passes the option is not, and an item with no owner never is. One
command leaves one record, under its own name. An event written by an earlier build has no `override` member;
that build wrote one only under the option.

- **A command typed at a plain terminal** has an ID of its own, `shell:` and the number of its process, so
  a person's next command is another caller. At a terminal, name the work item and add the option.
- **A caller with no usable thread ID** acts on no work item and starts none, with or without the option:
  `work start`, `start --work`, `verify`, `submit` and `done` end with
  `work_caller_unidentified` before anything is read from or sent to Colophon. An ID is read in one form
  by every comparison: without the padding around it, and only when every character in it can be seen. An
  ID that is empty, or holds a control or format character such as a null or a zero-width space, is no ID.
  So a caller's ID is never stored empty, padded or unreadable, as an owner, a submitter or the author of
  a receipt. Only code that builds a caller by hand has no usable ID.
- **A work item with no stored owner** is open to any caller that has an ID, and gets no record. A stored
  owner is compared exactly as it is stored, by the check that lets a caller in and by the record alike. A
  row that code outside the commands left with a padded or unreadable owner belongs to an ID no caller has:
  it is reached with the option, and that is recorded.
- **Starting an item again from its ticket** (`harness work start --ticket KEY`) is open to any thread that
  has an ID, on an open item and on a closed one. It makes that thread the item's owner, reopens a closed
  item, and leaves the record when the thread was not an owner before.

**A takeover moves ownership.** When a thread that is not an owner starts an item again, the item becomes
that thread's in the same write that records it. The earlier owner stays on the item as a party and stops
being an owner: its next command on that item is another thread's, refused without the option and recorded
with it. It takes the item back the way it was taken, with `harness work start --ticket KEY`, and that is
recorded too. An owner is known under every ID recorded for it, so a session that arrives under a new ID
next to one the item already holds is still the owner, and takes nothing over. A party that arrives only
under IDs the store cannot link to its earlier ones is treated as another thread: its start is recorded,
and ownership follows the IDs it arrived under.

### One ticket on two machines

Each machine has work items of its own, and none knows those of the others. So a start asks the ticket itself, and is
refused before anything is saved:

| Code | The ticket says |
| --- | --- |
| `work_ticket_held` | Another thread works on it. The message names it, its machine and how to write to it |
| `work_ticket_done` | It is done, and there is no item for it here |

**If that work is given up or finished:** `harness work start --ticket KEY --take-over`. It answers both, also when
someone hands you a ticket that they started themselves. Within one repository of one machine nothing changes: there the
start takes the item over, as above, and needs no option.

**Your own lead's ticket needs no option either.** If the thread that works on it gave you your work, and T3 says so, the
start takes the ticket over and tells you. The lead's `harness work status` then names the thread it went to.

**Who works on a ticket is a field of the ticket.** A start enters its thread and the number of its machine, and a close
takes them out again, if they are still the item's own. Of two starts at the same moment one is faster, and the other one
finds the ticket held. A thread that its own machine no longer lists as open holds nothing. If the field can't be
written, the start goes on and says so. A start while Colophon can't be reached looks at nothing.

### A closed work item

`harness work submit` and `harness work verify WORK_ID` are for open work. On a closed item they end with
`work_item_closed` before anything runs or is sent, for every caller, and print the ways on for the item
as it is:

```
This work item is closed, so the command did not run.
  To work on it again (this reopens it and makes you its owner):
    harness work start --ticket DEMO-41
```

Each way is a command that works for that item:

- **No ticket.** An item is started again from its ticket. One whose create still waits is given a ticket
  first, `harness work start --work WORK_ID --ticket KEY` with the key of a ticket that exists, and is then
  started from it with `harness work start --ticket KEY`. One with no ticket and no create waiting cannot
  be reopened; the way on is a new item.

Under `--json` the same is one object: `ok`, `code`, `hint` and `commands`.

The pending create of a closed item is still its owner's: `harness work start --work` asks for the owner or
the option there too. The command that closes an item (`work done`) accepts another thread on a closed item without the
option, as earlier builds do, and that change is recorded like any other thread's.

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

## Two builds side by side

A pending create with no type-specific values is written exactly as older builds write it, and any build
can send it. One that carries fields, a parent, an assignee or labels is written as `create_v2`. An older
build does not send it and does not fail on it: its `harness work sync` reports `OK` with nothing synced
and the item stays `[pending-sync]` until a current build syncs it.

A takeover is marked on the earlier owner's rows in the work store. A store an older build wrote gains the
mark at this build's first write to it, and until then no owner in it counts as displaced. An older build
does not read the mark. The installed release keeps only the stored owner, so it refuses the earlier owner
as this build does; a checkout build from between the two still takes the earlier owner for an owner.
