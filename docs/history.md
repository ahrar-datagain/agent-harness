# The daily text of what was said

`harness history` turns what was said in T3, Codex and Claude into plain text files: one per conversation
and day, in one small tree. They are easy to read and quick to search. Claude deletes a session after 30
days. Its text stays.

```sh
harness history find "whole phrase" word    # messages that hold all of it, newest first
harness history find word --since 30d --project NAME
harness history find --owner WORDS          # what the owner typed on any of our machines, up to some minutes ago
harness history find --owner --since 1d     # all of it since then; without words, the newest
harness history status                      # up to when the text goes, and what could not be read
harness history write                       # bring it up to date now
harness history forget THREAD...            # says what would go; --apply removes it for good
harness history nightly                     # shows the timer; --apply writes it, --remove ends it
```

**This text is for reading and searching. Something can be missing in it.** The source has the last word:
T3, or the session's file while it exists. Finding nothing does not prove that nothing was said.

## What the owner has typed, on all machines

`harness history find --owner` doesn't look into the text of this machine alone. It finds what the owner has typed on every
machine of ours on which agents work, newest first: day and time, project and thread, on which machine, and the sentence of an
agent before it that they answered (`to: …`). Nothing has to be set up or switched on for it.

The last lines of each answer say how far it goes. If a machine can't be asked, it is named, since when, and why:

```text
Asked: alpha, beta. What was typed there up to 4 min ago is in it.
NOT in it: what was typed on gamma since 3 hours (no connection).
```

| Typed | Found on the same machine | Found on the others |
| --- | --- | --- |
| In T3, also on a card that asks for a choice or a word | at once | with the next visit: at most 5 minutes later, or as soon as somebody searches there |
| In a terminal or an editor, and in threads that are gone from T3 | after the next night | after the next night |

**Only their own words count.** Not in it: messages of agents, also where T3 has them as the user's, schedules, approvals with a
click, answers on a card in a helper's thread (T3 doesn't say who gave them), and what came along with a thread from another
machine. That is found under the machine on which it was typed. Sessions that T3 took over from before its time aren't in it
either: much of them is from agents, and T3 can't say what. `harness history find` without `--owner` has them.

**A password doesn't leave the machine on which it was typed.** Each word goes through the [rules and the known
secrets](#what-the-text-may-hold) of that machine before it is kept or cut, the quoted sentence too. What goes into a card for a
password or a key isn't read at all. No rule sees a password that nobody has named, so a message of up to three words with
something in it that looks like one is found only on its own machine. As long as no night has gone through everything there, a
machine gives nothing.

Each machine keeps one list, of its own words, and leaves it at the [place for all](commits.md) when it goes there for the notes.
There it takes those of the others along. A list has two parts, up to the last night and since then. Each goes as a whole and
only if it has changed, so nothing is merged. What somebody forgets on one machine is gone from all with their next visits. The
lists lie in `said/` in the harness's state folder (0600). A machine that only takes runs (`no_vault = true`, or one that
stands only in `[helpers]`) gives none and gets none.

## Its settings

Each installation switches it on where systemd is, and writes the time zone of the machine down. The first run comes the next
night. **On a Mac** write the file yourself, and have launchd start `harness history write` once a day. Everything but the time
zone has a default in `history.toml`, in the harness's configuration folder (`~/.config/agent-harness`):

```toml
time_zone = "Europe/Berlin"     # required: it decides where a day ends
dir = "~/notes/history"         # optional: the default is history-text/ in the harness's state folder
nightly = "06:00"               # optional: when the nightly run starts, in time_zone
readers = ["any"]               # who may search. Without this line: claude and shell
```

`readers` says who gets an answer from `find`, sees what `forget` would remove, reads in `status` which sources have
gaps, and hears at session start when it is not kept up, by the [same names as for notes](memory.md#who-gets-what). `shell` is a person at a terminal. The text
holds what was said for every client. An installation that writes this file lets every provider read it. This decides what the
command hands out, not who can open the files: every agent runs as the same user.

The first run reads everything and can take an hour. `harness history write` begins it at once. You can stop it at
any time with Ctrl+C, and the next run goes on. **Until one run has gone through every source, `find` shows
nothing** and says so: a password can stand in the text by then that only a later source names as one. After
that, the nightly run keeps the text up to date. It gives way to [heavy work](room.md) that has the machine for itself, and
comes again later.

`time_zone` cannot change once text exists. To change it, choose a new `dir` and write the text again.

## How agents come upon it

Where there are settings, every session begins with one line: that there is such a text, up
to which night, and the command to search it. A [lead's hand-off](coordination.md) carries the same line,
and the [general rules](shared-rules.md) can tell agents who see it to look there before they ask a
person again. Without settings nothing is said, and nothing to an agent that
[`readers`](#its-settings) leaves out.

## What lies in the folder

| File | What it is |
| --- | --- |
| `2026/12/22/2026-12-22-<id>.txt` | What one thread or session said on that day |
| `state.json` | What was read, what belongs together, what was forgotten, how the last run went, and which sources have entries that could not be read |

Each file begins with its title, project, source, the time it was read, and how many entries could not be
understood. File names hold no title, so no secret can get into a name.

If something else changed `state.json` in any way, nothing is written and nothing is shown: it says what must
never be written again. Bring back a good copy. If there is none, choose a new `dir`, name there with
`harness history forget` what was forgotten before, and write the text again. A text by another version of the
harness is refused too, with its own message. It is not damaged.

Any tool can search the tree, for example `rg -i "two words" ~/.local/state/agent-harness/history-text`.
Prefer `harness history find`: it says up to when the text goes and which sources have gaps, and it never
shows a [known secret](#a-secret-that-is-named-directly-is-replaced-everywhere). To see a day at a glance, list the title
and project of each of its files:

```sh
rg -m2 --heading '^(# |project: )' ~/.local/state/agent-harness/history-text/2026/12/22
```

## One night

1. **Finish.** If the run before was cut off while a new secret was still in files, or this version of the
   harness knows more kinds of secrets, every file is cleaned first. That takes minutes.
2. **Look.** The run lists all threads and sessions, and takes those that changed. It notes what belongs
   together, and removes what belongs to something forgotten.
3. **Read and add.** It reads one after the other. A secret that is named for the first time goes on the list of
   known secrets at once, before anything else happens. Then the files get what they lack.
4. **Clean.** What was new on the list is taken out of all files. Only then does the state say that the night
   was good.

**A file is only ever added to.** A message stays in the day where it was first written, also when its
source has it no more. If its words changed, the later ones stand beside the first and say so. Only a
message that T3 was still writing is replaced, by its finished form.

When a source is gone, its text stays and says since when. If a file of the text is missing, it is written
again. If its source no longer has those words, the loss is counted and named. A run that ends anywhere does no
harm: the next one finishes it, and removes what it left half written. Two runs never work at the same time.
`find` works during a run and says that one is writing.

## What is not promised

- **A file that something else changed.** If its form is broken, it is left as it is and named as soon as a run
  or a search reads it. Its source is then read again every night, and no night counts as good until the file is
  whole again or gone. Known secrets are taken out of it all the same, unless the damage goes right through one.
  If only words were changed or the end is missing after a whole message, nobody notices.
- **A file that somebody brings back from an old copy.** It can hold a secret again, which `find` does not show, until
  its source changes the next time. And it lacks what was added since. While its source is still there, remove
  the file instead: the next night writes it again.
- **A draft that T3 gave up**, and a later message with the same id that begins with the same words. The later one
  takes the place of the draft.
- **Another tool than `find` during a run**, or after one that was cut off. A file can still hold a secret that
  is on the list already.
- **A source that names a secret and is gone before it was ever read.** Nobody knows that secret.
- **An older version of the harness that is pointed to the same folder on purpose.** It does not know this
  form.

## When something could not be read

A broken line or a kind of entry that this version does not know is counted. The count stands in the head
of its files, in `status`, and in **every** answer of `find`, also beside a hit: "approved" can be found
while the later "withdrawn" could not be read.

A folder or file that cannot be opened stops the run and the search: a part of the text, `state.json` or the list
of known secrets. What it holds could be neither used, cleaned nor found. The message names it. Give its owner
the right to read it, and run `harness history write`.

## Is it kept up?

Each answer names the last good night. If none went well for 26 hours, the line at session start says why.
After the second night it asks the session to tell its user, because Claude deletes on its own. It asks on the
first morning if waiting does not help: if a part of the text cannot be opened or something else changed it, if
the list of known secrets is lost, or if T3 stores its messages in another shape.
`harness doctor` says the same, and also when the timer is off or old. Nothing is sent to anybody.

The timer belongs to the systemd of this user. It has the lowest priority and a limit of two hours. If T3
is busy, the run ends with status 75 and is tried again after 20 minutes, three times. With another
scheduler, such as launchd on a Mac, call `harness history write` once a night. If it isn't kept up, session start says so there too.

## What the text may hold

**The text may hold client data, and passwords somebody typed in a sentence.** `find` says so in its first
line. Use what you find where you are. Do not copy it into tickets, commits, pages or messages.

Only the owner of the account can read the folders (0700, files 0600). Before anything is written, secrets
are replaced by a note such as `[github secret removed]`. One rule says what a secret is
(`credential_text.py`). It holds the shared [leak rules](protect-a-repository.md) and these shapes:

- a private key from its first line through its last. If a message holds only a part, what looks like the
  key goes. One line from the middle of a key, all by itself, can stay;
- a password in a sentence, also one of several words between quotes, a code or PIN, also in groups such
  as "482 913", and what looks like a password after a word such as "login", but not the number of a ticket such as
  ABC-1234 unless a sign gives it to that word, as in "login: ABC-1234";
- a value beside its name, as in `api_key: …`, `password (staging): …`, `the token is …`, `bearer …` or a table, or
  below it if it is all of its line, also without a colon as on a screen. The value itself must look like a
  secret, so "the token is expired" stays;
- a password before what it is: "… is the password", "use … to log in", "password … hai";
- a password that a command gets, as in `curl -u name:…`, `mysql -p…`, `sshpass -p …` or `redis-cli -a …`, and one
  in an address, also with signs such as `@` or `#` in it.

**A password or code that is a message of its own is not caught**, also not right after a question for it. Nothing in it
says what it is, and to guess would take ordinary answers out of the text. If an agent needs a secret from you, let it
use T3's own request for one: that value never gets into this text. If one was typed all the same, write "the password
is …" with it once. Unless it is made of words and numbers only, it then goes everywhere.

A password that looks like an ordinary word, stands far from any hint, or is named in a language this rule does not
know, can stay. Names, amounts, addresses and paths stay on purpose, because people search by them.

### A secret that is named directly is replaced everywhere

People write "the password is …" once and later type only the value. So such a value is remembered, and replaced
wherever else it stands, also in the text of a source that is long gone.

- **What is remembered: a secret that the text names directly and that cannot be an ordinary name. Any other is hidden
  only where it is named.**
  - *Directly* means behind its name on the same line with `:`, `=` or "is", in a command where nothing else can stand
    (`sshpass -p …`, `curl -u name:…`), or in an address before its host. A key, token or secret needs 16 characters.
    "Use … to log in", a table, or a value below its name is not direct.
  - *An ordinary name* is made of words and numbers. So "Garden2026" is hidden behind "password:" and stays where it
    stands alone, and "Garden2026!" goes everywhere. A password that a program made of words, such as
    "Tulip-Garden-7-River", is such a name too.
  - It has 8 to 200 characters without a blank, with three of these four: small letters, capitals, digits, signs.
- **Why not more.** A wrong hit costs one word in one message. A wrong memory takes that word out of everything, and no
  command takes a single value off the list.
- **What is not found.** A value with a letter or digit directly beside it (except behind the flags `-p`, `-P` and
  `-a`), in another spelling such as `%40` for `@`, or cut by more than one line end.

The list of known secrets lies by itself in `history-secrets/` in the harness's state folder (0600). It
holds a random key and a keyed fingerprint of each value, never a value. **Whoever has this file can still
test guesses.** It never leaves this machine.

**No answer shows a secret on this list, and after a good night it stands in no file.** If the list is missing,
damaged, older than the text or another one, **nothing is written and nothing is shown**: a password whose
source is gone could come back in the clear. Bring back a good copy. If there is none, `harness history write
--new-secrets` starts a new list and reads every source again. The text that is there stays clean. What only a
source had named that is gone is not known any more.

When a new version of the harness knows more kinds of secrets, the next run goes through all files once.
When it takes other words from a source or compares them in another way, the next run reads the sources again:
only those of T3, Codex or Claude if just the part for that one changed, otherwise all.

## What goes in

| In | Out |
| --- | --- |
| Messages of people and agents, briefs between agents, schedules | Command output, file contents, tool results |
| Questions put to the owner, with the answers | Reasoning, also the part T3 stores as messages |
| Approvals with their outcome | T3's own notes: checkpoints, notices, retries, to-do lists |
| Proposed plans, requests for a secret or a link (never the secret) | A report that repeats a message word for word |
| Reports of subagents that no message repeats | Names of changed files. Git has them |

Agents also write in the user's role. "Owner" therefore goes by the creator that T3 names, not by the
role. In a subagent's thread T3 marks every answer as the user's, even if an agent gave it. Such an answer
says so.

### Sessions of Codex and Claude

T3 runs Codex and Claude itself and has those words in its threads. So only these are read from the
programs' own files (`~/.codex/sessions`, `~/.codex/archived_sessions`, `~/.claude/projects`, or the
folders named by `CODEX_HOME` and `CLAUDE_CONFIG_DIR`):

- sessions that T3 did not start. In a terminal, an editor or a desktop app a person types. In a script or
  a subagent the prompt is a brief;
- what somebody typed, or another agent sent, while Claude was still working. Claude keeps that apart from its
  messages, with a mark that says whose words they are;
- lines that somebody typed outside T3 in a session of T3. Claude marks them. Codex does not, so in a
  session that T3 began they are missing.

What T3's thread of a session already has, with the same id, speaker and words, is not written again.

A fork begins with all that the other session had until then. That is left out too, as long as the text of the
other one has it: with the same id and words, and from before the fork began. From the first message on that is
not there, everything is written. Codex also marks what it copied for a helper, but in older files it marks
everything, also what the helper said. So nothing is left out for that mark. In doubt a message stands twice,
and none is missing.

What a helper of Claude inside T3 remarks between two steps is missing if T3 does not have it. Its brief and
its report are there.

A session that T3 ran without a thread is left out, and `status` counts it. A thread deleted in T3 does not
come back through its session or the helpers of that one, also if a file between them is gone. What was
written of them before counts as gone, like the thread.

## Forgetting

`harness history forget THREAD...` says how many conversations and days would go, and names them. With
`--apply` they are removed from every day, and nothing writes them again. T3, Codex and Claude keep what
they have.

Everything of the same conversation goes along: the thread, its sessions, and the helpers of all of them at
any depth, because their briefs repeat its words. That holds for what T3 links only later, and for what it
no longer links. For a thread that led many others this can be hundreds, so look at the names first.

A thread that was forked off in T3 has no words of the other. It is named and stays. T3 does not note which
thread started another one that stands by itself, so nobody can name those.

## This, T3's own search, or notes

- **`t3_thread_search`** knows this minute and links to the thread, but looks in one project unless another
  is named.
- **The daily text** goes up to the last good night, over all projects and programs, with dates, and also
  has what is gone elsewhere. It has only what was said on this machine.
- **`harness history find --owner`** has what the owner typed [on all machines](#what-the-owner-has-typed-on-all-machines),
  up to some minutes ago.
- **[Notes](memory.md)** say what a project knows or has decided. They are short and kept on purpose:
  `harness memory find`.

## Cost

T3 is asked for the revisions of 500 threads at a time, and changed threads are read in groups of at most 100 with
a fixed number of statements per group. No statement stays open while files are written, so T3's log does
not grow. One group is held in memory at a time.

`find` needs no index. With [ripgrep](https://github.com/BurntSushi/ripgrep) it goes through all files once.
Without it the results are the same and take longer. Case does not matter, and neither does how a letter
was put together: "strasse" finds "Straße".
