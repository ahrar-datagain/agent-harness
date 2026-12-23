# The daily text of what was said

`harness history` turns what was said in T3, Codex and Claude into plain text files: one per conversation
and day, in one small tree. They are easy to read and quick to search. Claude deletes a session after 30
days. Its text stays.

```sh
harness history find "whole phrase" word    # messages that hold all of it, newest first
harness history find word --owner --since 30d --project NAME
harness history status                      # up to when the text goes, and what could not be read
harness history write                       # bring it up to date now
harness history forget THREAD...            # lists the files; --apply removes them for good
harness history nightly                     # shows the timer; --apply writes it, --remove ends it
```

**This text is for reading and searching. Something can be missing in it.** The source has the last word:
T3, or the session's file while it exists. Finding nothing does not prove that nothing was said.

## Set it up

Create `history.toml` in the harness's configuration folder (`~/.config/agent-harness`):

```toml
time_zone = "Europe/Berlin"     # required: it decides where a day ends
dir = "~/notes/history"         # optional: the default is history-text/ in the harness's state folder
nightly = "06:00"               # optional: when the nightly run starts, in time_zone
readers = ["claude", "shell"]   # optional, and this is the default: who may search. Also codex, antigravity, any
```

`readers` says who gets an answer from `find` and hears of the text at session start, by the
[same names as for notes](memory.md#who-gets-what). `shell` is a person at a terminal. The text holds what was said
for every client, so other providers get it only if you name them. This decides what the command hands out, not who
can open the files: every agent runs as the same user.

Then run `harness history write` once. The first run reads everything and can take an hour. You can stop
it at any time with Ctrl+C, and the next run goes on. After that, `harness history nightly --apply` keeps
the text up to date.

`time_zone` cannot change once text exists. To change it, choose a new `dir` and write the text again.

## How agents come upon it

Where the nightly run is switched on, every session begins with one line: that there is such a text, up
to which night, and the command to search it. A [lead's hand-off](coordination.md) carries the same line,
and the [shared rules](shared-rules.md) tell agents who see it to look there before they ask a
person again. Without the nightly run nothing is said, and nothing to an agent that
[`readers`](#set-it-up) leaves out.

## What lies in the folder

| File | What it is |
| --- | --- |
| `2026/12/22/2026-12-22-<id>.txt` | What one thread or session said on that day |
| `2026/12/22/_day.txt` | The conversations of that day: time, title, project and file |
| `2026/12/22/_owner.txt` | Only what a person typed |
| `state.json` | What was forgotten, how the last run went, and which sources have entries that could not be read |
| `sources.json` | What was read, and when it last changed. If it is lost, everything is read again |

Each file begins with its title, project, source, the time it was read, and how many entries could not be
understood. File names hold no title, so no secret can get into a name.

Any tool can search the tree, for example `rg -i "two words" ~/.local/state/agent-harness/history-text`.
Prefer `harness history find`: it says up to when the text goes and which sources have gaps.

## One night

1. **Look.** The run lists all threads and sessions and reads those that changed.
2. **Learn.** It stores the secrets it finds in them and replaces them in all text that is there.
3. **Write.** Only then it writes what it read.

A conversation that changed is written again. A message takes the place of the one before by its id. **A
message that the source has no more stays**, so a source that got shorter takes nothing out of the text.

When a source is gone, its text stays and says since when. A message that T3 is still writing is taken as
it stands, with a note, and replaced the next night.

A run that ends anywhere does no harm: the next one does that part again. Two runs never work at the same
time.

## When something could not be read

A broken line or a kind of entry that this version does not know is counted. The count stands in the head
of the file, in `status`, and in **every** answer of `find`, also beside a hit: "approved" can be found
while the later "withdrawn" could not be read.

## Is it kept up?

Each answer names the last good night. If none went well for 26 hours, the line at session start says why.
After the second night it asks the session to tell its user, because Claude deletes on its own. `harness
doctor` says the same, and also when the timer is off or old. Nothing is sent to anybody.

The timer belongs to the systemd of this user. It has the lowest priority and a limit of two hours. If T3
is busy, the run ends with status 75 and is tried again after 20 minutes, three times. With another
scheduler, call `harness history write` once a night. The line at session start then stays away.

## What the text may hold

**The text may hold client data, and passwords somebody typed in a sentence.** `find` says so in its first
line. Use what you find where you are. Do not copy it into tickets, commits, pages or messages.

Only the owner of the account can read the folders (0700, files 0600). Before anything is written, secrets
are replaced by a note such as `[github secret removed]`. One rule says what a secret is
(`credential_text.py`). It holds the shared [leak rules](protect-a-repository.md) and these shapes:

- a private key from its first line through its last. If a message holds only a part, what looks like the
  key goes. One line from the middle of a key, all by itself, can stay;
- a password in a sentence, also one of several words between quotes, a code or PIN, also in groups such
  as "482 913", and what looks like a password after a word such as "login";
- a value beside its name, as in `api_key: …`, `the token is …`, `bearer …` or a table, or below it if it
  is all of its line. The value itself must look like a secret, so "the token is expired" stays.

A password that looks like an ordinary word, or stands far from any hint, can stay. Names, amounts,
addresses and paths stay on purpose, because people search by them.

### A secret named once is replaced everywhere

People write "the password is …" once and later type only the value. So each value that was replaced is
remembered, and replaced wherever else it stands, also in the text of a source that is long gone.

- **What is remembered.** The text must have said that it is a secret, and the value must look like one: 8
  to 200 characters without a blank, with three of these four: small letters, capitals, digits, signs.
- **What is not found.** A value with a letter or digit directly beside it, in another spelling such as
  `%40` for `@`, or cut by more than one line end.

The list of known secrets lies by itself in `history-secrets/` in the harness's state folder (0600). It
holds a random key and a keyed fingerprint of each value, never a value. **Whoever has this file can still
test guesses.** It never leaves this machine.

If the list is missing, damaged or older than the text, **nothing is written and nothing is shown**: a
password whose source is gone could come back in the clear. Bring back a good copy. If there is none,
`harness history write --new-secrets` starts a new list and reads every source again. The text that is
there stays clean. What only a source had named that is gone is not known any more.

## What goes in

| In | Out |
| --- | --- |
| Messages of people and agents, briefs between agents, schedules | Command output, file contents, tool results |
| Questions put to the owner, with the answers | Reasoning, also the part T3 stores as messages |
| Approvals with their outcome | T3's own notes: checkpoints, notices, retries, to-do lists |
| Proposed plans, requests for a secret or a link (never the secret) | A report that repeats a message word for word |
| Reports of subagents that no message repeats | Names of changed files. Git has them |

Agents also write in the user's role. `_owner.txt` therefore goes by the creator that T3 names, not by the
role. In a subagent's thread T3 marks every answer as the user's, even if an agent gave it. Such an answer
says so.

### Sessions of Codex and Claude

T3 runs Codex and Claude itself and has those words in its threads. So only these are read from the
programs' own files (`~/.codex/sessions`, `~/.codex/archived_sessions`, `~/.claude/projects`, or the
folders named by `CODEX_HOME` and `CLAUDE_CONFIG_DIR`):

- sessions that T3 did not start. In a terminal, an editor or a desktop app a person types. In a script or
  a subagent the prompt is a brief;
- lines that somebody typed outside T3 in a session of T3. Claude marks them. Codex does not, so in a
  session that T3 began they are missing.

A message that T3's thread or the session above a fork already has under the same id is not written again.
Without the same id it stands twice. A session that T3 ran without a thread is left out, and `status`
counts it. A thread deleted in T3 does not come back through its session.

## Forgetting

`harness history forget THREAD... --apply` removes a conversation from every day and from the views: the
thread, its sessions and their helpers, also those that T3 links to it only later. Nothing writes it
again. Without `--apply` it only lists the files. T3, Codex and Claude keep what they have.

## This, T3's own search, or notes

- **`t3_thread_search`** knows this minute and links to the thread, but looks in one project unless another
  is named.
- **The daily text** goes up to the last good night, over all projects and programs, with dates, and also
  has what is gone elsewhere.
- **[Notes](memory.md)** say what a project knows or has decided. They are short and kept on purpose:
  `harness memory find`.

## Cost

T3 is asked once for all revisions, and changed threads are read in groups of at most 100 with a fixed
number of statements per group. No statement stays open while files are written, so T3's log does not grow.
About 50 million characters are held in memory at a time.

`find` needs no index. With [ripgrep](https://github.com/BurntSushi/ripgrep) it goes through all files once.
Without it the results are the same and take longer. Case does not matter, and neither does how a letter
was put together: "strasse" finds "Straße".
