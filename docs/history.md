# The daily text of what was said

T3 keeps every message in one large database, beside command output that is many times larger.
`harness history` writes what was said as plain Markdown, one file per thread and day, and finds
it again. It adds the Codex and Claude sessions that T3 did not run, and the prompts typed in a
terminal. All sources are only read.

```sh
harness history write                       # everything that is new, changed or missing
harness history write --since 2026-01-31    # read all days of T3 from there again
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
change it, choose a new `dir` and write it again. Nothing runs by itself yet: call
`harness history write` once a night. A run takes a lock, so two never work at the same time.

The first run writes everything the sources hold and can take an hour. It can be stopped at any
time: after Ctrl+C or a `SIGTERM` it finishes the day or session at hand, and the next run goes on.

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
left out in silence. The lists are in `history_rules.py`.

## Sessions that T3 did not run

T3 starts sessions of its own with Codex and Claude and has their words. Each program notes who
started a session, or each line of one, and `write` takes only what does not carry T3's name. It
reads `~/.codex/sessions`, `~/.codex/archived_sessions` and `~/.claude/projects`, or the folders
named by `CODEX_HOME` and `CLAUDE_CONFIG_DIR`. Such a text names its session where others name
their thread, as `codex:<id>` or `claude:<id>`.

- **A session T3 took over later** is compared with T3's text piece by piece. Only what T3 lacks is
  written, in a file of its own that names T3's thread. A thread deleted in T3 does not come back
  through its session.
- **Typed prompts** come from `history.jsonl` in both folders. Claude deletes a session after 30
  days, but keeps this list. A prompt that the session's own file has is not written twice. Of a
  long pasted text the list may hold only a mark, which then stays in the text.
- **Whose words.** In a terminal, an editor or a desktop app a person types, so the prompt goes into
  `_owner.md`. In a script such as `codex exec`, and in a subagent, it is a brief.
- **What a fork or a subagent copied** from the session above it is left out.

`sources.json` beside the text says for every session file what became of it. A file that has not
changed is not opened again. One limit: Codex notes only who started a session. If a person goes on
with a session of T3 in a terminal, those words are not taken.

## What a run guarantees

- **One file per thread and day.** The name is fixed when the file is first written. A new title
  changes the text, never the name.
- **A day never becomes shorter.** What T3 no longer has stays in the text. The run says so once.
- **Late changes are taken.** Each run reads the last seven days again. A message that is still
  being written, or a file that cannot be read, also holds the day from which the next run starts.
- **Missing days are found.** For all older days a run counts what T3 holds of each thread against
  the lists, and reads the days on which T3 has more. T3 can take over an old session with its old
  dates, so a fixed look back would miss it. `status` shows how many such days there are now.
- **A file changed by something else is left alone** and reported, with exit status 1.
- **A changed table stops the run** before anything is written.

`lists/` beside the text holds one JSON file per thread. For each day it names every piece that
went in: origin id, kind, time and the SHA-256 of its text as written, how many pieces were left out
and why, how many rows of T3 were read, and the version of the rules. A count can match while a
word is missing. A proof that a text is whole compares the digests in this list instead.

`forget` also removes what a thread's session file added to its text.

## This or T3's own search

`t3_thread_search` knows this minute and links to the thread. It looks in one project unless
another is named, gives one hit per thread, and leaves out subagent, archived and deleted threads
and the answers to questions. The text has all of these up to the last run, every hit, and dates.
A thread deleted in T3 stays in the text it already has, and gets none if it was deleted before.

## Cost

A run uses four statements for each day it reads again, seven for each new day and at most three
more to count, for one thread or for thousands. With [ripgrep](https://github.com/BurntSushi/ripgrep) installed, `find` reads 2.5 GB
in about a second. Without it the results are the same and take longer.
