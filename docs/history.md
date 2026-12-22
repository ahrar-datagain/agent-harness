# The daily text of what was said

T3 keeps every message in one large database, beside command output that is many times larger.
`harness history` writes what was said as plain Markdown, one file per thread and day, and finds
it again. It adds the Codex and Claude sessions that T3 did not run, and the prompts typed in a
terminal. All sources are only read.

```sh
harness history write                       # everything that is new, changed or missing
harness history write --since 2026-01-31    # read every source again that reaches that day
harness history check                       # compare the whole text with its sources, piece by piece
harness history find "whole phrase" word    # messages that hold all of it, newest first
harness history find word --owner --since 30d --project NAME
harness history status
harness history forget THREAD               # lists the files; --apply removes them for good
harness history nightly                     # shows the timers; --apply writes them, --remove ends them
harness history report                      # is the text kept up, and does the lead know
```

## Set it up

Create `history.toml` in the harness's configuration folder (`~/.config/agent-harness`):

```toml
time_zone = "Europe/Berlin"     # required: it decides where a day ends
dir = "~/notes/history"         # optional: the default is history/ in the harness's state folder
nightly = "06:00"               # optional: when the nightly run starts, in time_zone
report_to = "~/work/project"    # optional: the project whose lead hears of a failed night
```

`time_zone` cannot change once text exists, because every day would be cut in another place. To
change it, choose a new `dir` and write it again. A run takes a lock, so two never work at the
same time.

The first run writes everything the sources hold and can take an hour. It can be stopped at any
time: after Ctrl+C or a `SIGTERM` it finishes the threads or the session at hand, and the next run
goes on.

## Every night, and who hears of a failed one

`harness history nightly --apply` writes two timers for the systemd of this user and switches them
on. Run it with the installed harness. An update of the harness needs no new step. `harness doctor`
says when the timers are missing, off or not as this version writes them. With another scheduler,
call `harness history write` once a night and `harness history report --send` a few times a day.

The run has the lowest priority and a limit of two hours. If T3 is busy it ends with status 75 and
is tried again after 20 minutes, three times.

One answer says whether the text is kept up: `harness history report`. Each run has a number, and
the numbers say which came last, because a clock can be set back. Only the age of the last whole run
needs the clock, so the answer also notices a timer that is off or a machine that was.

| Answer | Meaning |
| --- | --- |
| late | no whole run in the last 26 hours |
| died | a run started and never finished |
| failed | a run ended with a named reason |
| partly | a run ended, and some threads or sessions are not in the text as they are now |
| stopped | somebody ended the last run. The next one goes on, so nobody is told |
| look | the text is kept up, but something could not be read, is of an unknown kind or was wrong |
| unknown | whoever asks cannot read the record. This says nothing about the night |

Asking needs no right to write, so a session in a sandbox gets the same answer.

Two ways carry it, and neither needs the other:

- **A message to the lead** of the project in `report_to`, as `harness team` has it on record. It
  comes at once for something new, then once a day while it lasts, and once when it is over. A
  finding (look) is told once per kind, whatever its number, and again only after a week without it.
  The check runs after every run and four times a day. It uses the harness's own
  [bridge to T3](../integrations/t3-delivery/README.md), which has to be set up for that project.
- **A line at the start of every session** in that project. It says whether the lead has a message
  about it. If nobody could be told it says why, and to tell the owner. Without `report_to` every
  session gets the line.

The message goes into the queue of the lead's thread. T3 never gives a queued message to a question
that waits there. At a thread at rest it starts a turn, at one that works it waits for the end of the
turn. A thread that is settled, archived or deleted gets nothing, because a message would wake it.
One limit: a thread that is settled in the instant between that look and the message is woken.

That T3 took the message does not mean that somebody got it. T3 holds the queue of a thread whose last
turn failed or ran into a limit, until a person writes there. A message that still waits after three
hours counts as told to nobody. No second one is put behind it, and the line says so.

`harness history report --drill` sends a message marked DRILL. Use it once after the set-up: a
report that was never seen to arrive is not proven.

## What the text may hold

**The text may hold client data, and passwords somebody typed in a sentence.** `find` prints this
as its first line, and `--json` carries it as `note`. It prints to whichever session asks, as T3's
own search does. Use it there. Do not copy it into tickets, commits, pages or messages.

Folders are readable by their owner only (0700, files 0600). Before anything is written, secrets
are replaced by a note such as `[github secret removed]`. One rule says what a secret is
(`credential_text.py`). It holds the shared [leak rules](protect-a-repository.md) and these shapes:

- a private key from its first line through its last. If a message holds only a part, what looks
  like the key goes. One line from the middle of a key, all by itself, can stay;
- a password in a sentence, also one of several words between quotes, a code or PIN, and what looks
  like a password after a word such as "login". An address or a version there stays;
- a value beside its name, as in `api_key: …`, `the token is …`, `bearer …` or a table, or below it
  if it is all of its line. The value itself must look like a secret, so "the token is expired" and
  "pass: 12, fail: 0" stay.

A false hit costs one word here and would block a push there, so these shapes change no check of a
push. A password that looks like an ordinary word, or stands far from any hint, can stay. Names,
amounts, addresses and paths stay on purpose, because people search by them.

### A secret named once is replaced everywhere

People write "the password is …" once and later type only the value. So the text remembers what it
replaced, and replaces it wherever else it stands, also in text written long before
(`history_known.py`).

- **What is remembered.** The text must have said that it is a secret, and the value must look like
  one by itself: 8 to 200 characters without a blank, with three of these four: small letters,
  capitals, digits, signs. `-`, `_`, `.`, `/` and `:` do not count as signs. Words, file names and the
  ids of commits, threads and models have two at most. An e-mail or web address is never remembered.
  It is only replaced where it stands behind a word such as "password".
- **How it is found again.** Between two boundaries, which is every place not between two letters or
  digits. That covers quotes, `user:VALUE@host`, a full stop behind it, the `-p` of a command, and a
  line end in the middle.
- **What is not found.** A value with a letter or digit directly beside it, in another spelling such
  as `%40` for `@`, shortened, or cut by more than a line end. A value of only small letters and
  digits is never remembered. Neither is one that only stood near a word such as "login".
- **What it costs.** A run that learned something looks through all text once and rewrites only the
  files that hold the value. A run that learned nothing reads no old text. If a run ends before that
  is finished, the next one begins with it and goes through every text.

`fingerprints.json` beside the text holds a random key, a keyed fingerprint (HMAC-SHA256) and the
kind of each value, and which lengths occur. It holds no value. **But whoever has this file can test
guesses, and will find a short password.** It has the protection of the text, and it must never be
copied, not even into a backup of the text. A new machine starts a new one and learns again.

### When the rules get better

A new version of the rules makes the next run read every source again, so the whole text follows it.
That takes as long as the first run. A text whose source is gone is held against the new rule too, but
only for secrets that still stand in it.

## What goes in

| In | Out |
| --- | --- |
| Messages of people and agents, briefs between agents, schedules | Command output, file contents, tool results |
| Questions put to the owner, with the answers | Reasoning, also the part T3 stores as messages |
| Approvals with their outcome | T3's own notes: checkpoints, notices, retries, to-do lists |
| Proposed plans, requests for a secret or a link (never the secret) | A report that repeats a message word for word |
| Reports of subagents that no message repeats | |
| Names of changed files, as T3 recorded them | |

`_owner.md` in each day's folder holds only what a person typed. Agents also write in the user's
role, so the creator T3 names decides, not the role. In a subagent's thread T3 marks every answer
to a question as the user's, even if an agent gave it. Such an answer is included with a note that
says so.

A kind of item this version does not know is reported by `write`, with exit status 1. It is never
left out in silence. The lists are in `history_rules.py`.

## Sessions that T3 did not run

T3 starts sessions of its own with Codex and Claude and has their words. Each program notes who
started a session, or each line of one, and `write` takes only what does not carry T3's name. It
reads `~/.codex/sessions`, `~/.codex/archived_sessions` and `~/.claude/projects`, or the folders
named by `CODEX_HOME` and `CLAUDE_CONFIG_DIR`. Such a text names its session where others name
their thread, as `codex:<id>` or `claude:<id>`.

- **A session T3 took over later** is compared with T3's text piece by piece. Only what T3 lacks is
  written, in a file of its own that names T3's thread. A piece is the same if it has the same id, or
  the same words on the same side of the conversation within a minute. Each message accounts for one,
  so "yes" said three times stays three times. A thread deleted in T3 does not come back through its
  session.
- **Typed prompts** come from `history.jsonl` in both folders. Claude deletes a session after 30
  days, but keeps this list. A prompt that the session's own file has within a day is not written
  twice: one typed while the agent works waits for its turn. Of a long pasted text the list may hold
  only a mark, which then stays in the text.
- **Whose words.** In a terminal, an editor or a desktop app a person types, so the prompt goes into
  `_owner.md`. In a script such as `codex exec`, and in a subagent, it is a brief.
- **What a fork or a subagent copied** from the session above it is left out.

One limit: Codex notes only who started a session. If a person goes on with a session of T3 in a
terminal, those words are not taken.

## What a run guarantees

Every source has a **revision**: for a thread the number and the id of T3's last log entry about it
and the project's title, for a file its size and times, for the prompts of a session their digest.
The version of the rules belongs to each. `sources.json` beside the text says which revision of every
source is in the text, and is written last. A run asks for the revisions of all sources and reads those
that differ. At the end it reads `sources.json` back from the disk and counts what is still behind.

- **Whatever changes is taken**, however old it is: a late message, a question answered after days, a
  new title, a thread that T3 takes over with its old dates. Nothing depends on a look back of some
  days. Any other revision counts, not only a higher one, so a restored T3 is noticed too.
- **Nothing is taken away.** What a source no longer holds stays in the text, and its list marks it.
  That is neither a fault nor work for a run. Only `forget` removes text.
- **One file per thread and day.** The name is fixed when the file is first written. A new title
  changes the text, never the name. Only a secret in the title changes the name too.
- **A run that dies is made good.** The list of a source is written before its files, with the old
  and the new digest of each, so the next run knows what the last one was at. It needs no source for
  that.
- **A message still being written** is in the text as it is now, with a note, and is replaced when it
  is done.
- **A file changed by something else is left alone** and reported, with exit status 1. One that was
  removed is written again.
- **A changed table stops the run** before anything is written.

A revision only promises that nothing changed. `harness history check` is the proof: it reads all
sources, compares every piece with the text and writes again what differs. Every run does that for one
hundredth of the sources in turn, and `report` tells of a text that was wrong.

`lists/` beside the text holds one JSON file per thread. For each day it names every piece that
went in: origin id, kind, time and the SHA-256 of its text as written, and how many pieces were left
out and why.

`forget` also removes what a thread's session file added to its text.

## This or T3's own search

`t3_thread_search` knows this minute and links to the thread. It looks in one project unless
another is named, gives one hit per thread, and leaves out subagent, archived and deleted threads
and the answers to questions. The text has all of these up to the last run, every hit, and dates.
A thread deleted in T3 stays in the text it already has, and gets none if it was deleted before.

## This or notes

The text answers what was said, word for word, and when. What a project knows or has decided belongs into
[notes](memory.md), which `harness memory find` searches. They are short, dated and kept on purpose.

## Cost

A run asks T3 once for all revisions, and reads changed threads in groups of at most 100 with a fixed
number of statements per group. No statement stays open while files are read or written, so T3's log
does not grow. A night on which nothing changed writes nothing but its own record.

One thread or session is held in memory whole, with all its days, so the largest one decides how much
memory a run needs.

With [ripgrep](https://github.com/BurntSushi/ripgrep) installed, `find` took 1.4 to 5.2 seconds for
616 MB of text on a busy machine. Without it, or for words without a plain letter such as "дома", the results are the same and take
longer. Case does not matter, and neither does how a letter was put together: "strasse" finds
"Straße".
