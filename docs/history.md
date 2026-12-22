# The daily text of what was said

T3 keeps every message in one large database, beside command output that is many times larger.
`harness history` writes what was said as plain Markdown, one file per thread and day, and finds
it again. T3's file is only read.

```sh
harness history write                       # the last seven days and today
harness history write --since 2026-01-31    # the first run, or a missing stretch
harness history find "whole phrase" word    # messages that hold all of it, newest first
harness history find word --owner --since 30d --project NAME
harness history status
harness history forget THREAD               # lists the files; --apply removes them for good
```

## Set it up

Create `history.toml` in the harness's configuration folder (`~/.config/agent-harness`):

```toml
time_zone = "Europe/Berlin"     # required: it decides where a day ends
dir = "~/notes/history"         # optional: the default is history/ in the harness's state folder
```

`time_zone` cannot change once text exists, because every day would be cut in another place. To
change it, choose a new `dir` and write it again with `--since`. Nothing runs by itself yet: call
`harness history write` once a night. A run takes a lock, so two never work at the same time.

## What the text may hold

**The text may hold client data, and passwords somebody typed in a sentence.** `find` prints this
as its first line, and `--json` carries it as `note`. It prints to whichever session asks, as T3's
own search does. Use it there. Do not copy it into tickets, commits, pages or messages.

Folders are readable by their owner only (0700, files 0600). Before anything is written, secrets
are replaced by a note such as `[github secret removed]`. The rules are the shared
[leak rules](protect-a-repository.md) plus a stricter set for passwords, codes and PINs in ordinary
sentences. A false hit costs one word here and would block a push there, so the stricter set
belongs to the history only. A password that looks like an ordinary word, or stands far from any
hint, can stay. Names, amounts, addresses and paths stay on purpose, because people search by them.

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
left out in silence. The lists are `ITEMS_READ` and `ITEMS_OUT` in `history_rules.py`.

## What a run guarantees

- **One file per thread and day.** The name is fixed when the file is first written. A new title
  changes the text, never the name.
- **A day never becomes shorter.** What T3 no longer has stays in the text. The run says so once.
- **Late changes are taken.** Each run reads the last seven days again. A message that is still
  being written, or a file that cannot be read, also holds the day from which the next run starts.
- **A file changed by something else is left alone** and reported, with exit status 1.
- **A changed table stops the run** before anything is written.

`lists/` beside the text holds one JSON file per thread. For each day it names every piece that
went in: origin id, kind, time and the SHA-256 of its text as written, how many pieces were left out
and why, and the version of the rules. A count can match while a word is missing. A later proof
compares with this list instead.

## This or T3's own search

`t3_thread_search` knows this minute and links to the thread. It looks in one project unless
another is named, gives one hit per thread, and leaves out subagent, archived and deleted threads
and the answers to questions. The text has all of these up to the last run, every hit, and dates.
A thread deleted in T3 stays in the text it already has, and gets none if it was deleted before.

## Cost

A run uses four statements for each day it reads again and seven for each new day, for one thread or
for thousands. With [ripgrep](https://github.com/BurntSushi/ripgrep) installed, `find` reads 2.5 GB
in about a second. Without it the results are the same and take longer.
