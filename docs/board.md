# The board: how far each piece of work is, for people

**Whoever says something at the [desk](desk.md) moves its piece on a page that people read.** Nobody keeps the page, and there
is nothing to close. It is worked out anew each time from what is there anyway, so nothing old stays on it.

## As an agent

```sh
harness desk say --people "The list of orders is there at once"     # as soon as you know it
```

One sentence, 160 letters at most: what it is good for, in words that somebody understands who has never seen a commit. It
holds until you say another one, whatever lines follow. [Each hand-in](desk.md#as-an-agent) asks for it once more, so that it is
about what goes out. If you say `nothing` there, because people notice nothing, the last one stays on the board. **A piece without such a sentence is only counted on the page.** If
your lead has a board, `harness desk say` tells you as long as the sentence is missing. No names of clients. Where the list of
private names is, a sentence with one of them is refused.

**Your thread is no piece.** Once what you have built is out, it stands under "Out", whatever you do next. The next part is a
piece of its own: say what it is good for, with `--unit NAME` if it has another name. `harness desk say` reminds you of that too.

**On the project page**, “Next” lists only changes with a sentence for people. Even after a change goes out,
`harness desk say --people "…"` corrects the last title you handed in under that name and keeps both examples.
Give the same `--unit NAME` if you used one, and a new name for the next part. A repair marked `nothing` after a request
for changes keeps the original title. To remove that title, say `--people nothing` on its own. The description on
your lead’s board stays as it was. On that board, “Out” keeps the words it had when the change went out, unless a private
name prevented them from appearing. With `[people]` and, for example, `our_words = ["reader", "hand-in"]` in the project's
`.harness.toml`, the desk asks once per commit whether you can describe what people can now do or see in their own words.
The change goes through either way.

## As a lead

```sh
harness desk board                          # what stands there, what is only counted and why, and when it went out last
harness desk board publish                  # send it now
harness desk board publish --replaces 7     # once: version 7 is live, and the board may take its place
harness desk board on                       # from now on by itself. `off` ends it, and the page stays as it is
```

`harness desk board` also draws the page into a folder here and says where. It asks Colophon for nothing.

## How far a piece is

First what people have, then what they get next, then the way there.

| On the page | How that is known |
| --- | --- |
| Out | Its last commit in the version is in the commit that is out. For 24 hours, then it is counted |
| Goes out next | The check of a version that has it is green, also if a newer one is still being checked. With the number of tests that passed, and after when, if no version goes out right now |
| Held up by the full check | A test was red in the newest version that has it |
| In the full check | The newest check that has it: by the list of the version, and by Git for what an earlier version brought along |
| Read, waits for the full check | GO for exactly this commit, or the lead has said that nobody has to read it |
| Came back from its reader, being read | [The readings](readings.md) of exactly this commit, with round and number of findings |
| Finished, waits for a reader | `--ready`, and nobody has read this commit |
| Nobody is on it right now | Its last line isn't `--ready`, and its thread is no longer open. Only said if its machine has just been heard |
| Being built | Its last line isn't `--ready`. The time is that of the last word |
| Also at work, without a word yet on how far | The list of names knows it, and its thread was at work in the last three hours. That a thread is open proves nothing |

- **Of each piece at most two things stand there:** what is out, with the words that it had then, and what is on its way. Of
  that a commit that was handed in says more than a word, one that has passed the check more than any other, and otherwise the
  last one more than those before. So a check that turns red after its piece was repaired moves nothing back. The next part
  never repeats the sentence that stands under "Out": it says what is new in it, or only its name.
- The newest six that are out stand there at once, and the others are folded up below them.
- **The time of "out"** is when this very version was installed here. If a newer one is already there, it is when the board saw
  it first, up to ten minutes later. On the first day it is when its check was green.
- A version that has passed and was left out when a newer one went out is no longer "next". Its pieces wait for another check.
- If a machine on which a piece is on its way hasn't been heard for half an hour, the page says since when.
- What the lead has dealt with (`harness desk take`) goes once nobody works on it any more.
- The desk is that of the lead in the settings, or of whoever leads in their place now.

## The list of each version

A piece often gets a new commit when it is put into a version. So whoever puts versions together writes a list for each check:
a folder for each check, with `pieces.txt` in it, and `verdict.txt` at its end.

```
commit 6b3347614dca640b3230a6408145ef48503c12c4
the list of orders = 31ed0752d7c6 > 9b65dbe70307 1289b77df371
the garden gate = 9c30553faa7a
```

The commit as it was handed in, then `>` and its commits in the version, the oldest first. Without `>` it went in as it was.
Twelve letters are enough. Lines that begin with `#` don't count, and those that nobody understands are named to the lead.

The name can be another one than at the desk. `--ready` has noted which commit belongs to which unit, so the board knows that
both are one piece, also after its thread has said something else. The commit before `>` therefore has to be the one that was
handed in.

The verdict is the last line of `verdict.txt` that begins with `GREEN` or `RED`, the name of the folder and the commit. If
`1234 passed` stands in it too, people read how many tests that were. Without one, a check has ended without a result once
nothing in its folder has changed for 40 minutes. A folder whose name ends in `-stopped` is no check.

## Settings

`~/.config/agent-harness/board.toml`, on each machine only what it knows. On the machine where the checks run:

```toml
checks = "~/checks"                 # the folder with a folder for each check
```

On the one machine that publishes, with the list of private names:

```toml
address = "our-board"               # the last part of the page's address
workspace = "our-workspace"         # at Colophon. If the key belongs to another one, nothing goes out
lead = "THREAD"                     # whose desk. `lead_at` names its machine if that is another one
repo = "~/code/project"             # the repository of the versions
out = "origin/main"                 # what is out: a branch, or "installed" for the harness itself
time_zone = "Europe/Berlin"
page = "~/pages/our-board"          # optional: a page of your own around the board
pieces = "~/pages/pieces.toml"      # optional: names and sentences to begin with
quiet = "~/quiet.tsv"               # optional: when nothing may go out
title = "What is out, and what comes next"   # optional
```

- **A page of your own** is a folder with `index.html`. The board takes the place between `<!-- harness board -->` and
  `<!-- /harness board -->`, and all the rest stays as you write it. Files that the page names in this folder go along, and
  no others. Whoever changes the page changes what goes out next: from then on nobody publishes it by hand.
- **The first names** stand in `pieces` as `[[piece]]` with `unit` (one name or several, also those in the lists of the
  versions), `name` and `says`. What an agent says itself is newer and counts. Two entries with the same `name` are two parts of
  one piece, each with its own sentence. `no_piece = ["name"]` at the top names what stands in the lists of the versions and is
  nothing for people, such as a commit that only joins two others.
- **A quiet time** is a line `2026-12-26 00:30`, a tab, when it ends, a tab, and what it is, for people. No version goes out
  then, and the board is silent too. Write `board` after one more tab if only versions wait and the board may go on: then the
  page says "goes out after 02:50". If one line can't be understood, or ends before it begins, nothing goes out at all.

It uses the key with which [walks](walks.md) are sent. For a page that is there already, say once with `--replaces` that the
board may take its place.

## What is certain about sending

- **The page is private and stays so:** members of the workspace, and nobody else. If it has been opened further, nothing goes
  out and the lead is told. After each send it is opened signed out, and that has to be refused.
- **What goes there:** names, the sentences for people, how far each piece is, rounds, the number of findings and of tests, and
  times. Never a line of the desk, a title, a branch, a file, a machine or what a version is called. A piece in whose words a
  private name or a key stands is only counted, and the lead reads which rule it has met. Then the finished page is searched as
  a whole.
- **A version that somebody else has published stays.** Before each send the live version has to be the one that was sent from
  here last. Otherwise nothing goes out until a person says `--replaces`.
- **At most every ten minutes, and only if something has moved.** Once in two hours it goes out all the same, as a sign of
  life. A page that is older than three hours says in red that something holds it up. Quiet times don't count for that, and
  during one the page says until when it lasts.
- **In a quiet time nothing is touched:** no store, no network, and nothing is begun in the five minutes before. A run takes
  four minutes at most.
- **What can't be read never becomes a page:** if the commit that is out, what the other machines have said or the checks of one
  of them can't be read, nothing goes out. The page stays as it is and says of when it is. The lead is told at once if somebody
  has to repair settings, and otherwise after an hour.
- **Colophon doesn't answer:** the next try comes after ten minutes, then later, once an hour at the end. After an hour the
  lead gets one line, and another one when it works again. Only a look at Colophon can say that: if a run has failed, the next
  one looks there also if nothing has moved. What needs a person is said at once. If the answer to a send is lost, the next run
  sees by the content whether it has arrived.

**One second stays open:** Colophon can't be told which version a publish is to replace. Whoever publishes between the look and
the send is replaced. That is noticed right after, and the lead reads the number of the version that lost its place. It is kept.

## What it doesn't do

It makes no tickets and closes none. It doesn't know how much of a piece is done, and it never says so. It needs systemd to
go out by itself. On another system, `harness desk board publish --due` in any timer does the same.
