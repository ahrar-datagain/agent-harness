# What became of each word of the owner

**T3 keeps whatever the owner types. Nobody kept what became of it.** On 22 December 2026 the owner asked for something in
one line. Eight summaries and 960 messages later they had to ask: "did you forget?" In five days that lead got 277 messages
from the owner and lost its memory 56 times. A summary mostly keeps the words, never the pictures, and never which of them
are done.

With captains, the project lead forwards the owner's words immediately to the responsible captain, then records the handoff.
Without captains the lead handles the request directly. The record points to the original words in T3 by thread and time.

## "What is open?"

```sh
harness desk open                 # what waits for the owner first and what was dropped, then what stands switched off, is
                                  # being worked on, heard, and done since yesterday
harness desk open --full          # every word in full
harness desk open --word 3fa2     # all of one word
harness desk open --words 20      # the last 20 requests typed in this T3 thread, skipping commands
```

It answers in any thread of the project. An agent that the owner asks tells them the list in plain words. The session of whoever leads begins
with one line about it if anything is open. **The list stays on the machine of its thread.** Any other machine says how
much is open, and in which thread the list is.

**A name known only from `--words` lasts 30 days from the last listing that included it**, even for a lead. This
doesn't change when the request arrived, restart a reminder or remove a note. To recover a name, run
`harness desk open --words 20` in the original thread. Increase the number until you see the request and use the
name now shown. If two requests in this project share a short name after a handover, the command gives longer
names. Check each with `harness desk open --word NAME` before writing a note.

Some older versions marked a request closed just by listing it. The record can look the same as a deliberate
`--nothing`, so the harness leaves it closed. If the request still needs work, find and check it as above, then use
`harness desk note NAME --matter "What is needed"` or give the number of its existing matter. Leave deliberate
closures alone.

## As a lead

```sh
harness desk note 3fa2 91bc --matter "The slow list" --state working --said "a writer is at it"
harness desk note --matter 4 --to "SLOW LISTS"    # that thread has it: its name, its ID or its link
harness desk note --matter 4 --state done --said "live since 10:40" --seen "/walks/slow-list-1045.png"
harness desk note --matter 7 --seen "0 test files in the live version at 10:45"
harness desk note --matter 5 --state dropped --said "nobody has used it for a year"
harness desk note --matter 6 --state off --said "the lead turns it on at 15:00"
harness desk note 77d0 --matter 4                 # one more word about the same matter
harness desk note 1e5a,0c42 --nothing             # "yes" and "go on" need no matter
```

- **`3fa2` is the short name of a word.** Between two steps you read which ones have no note yet: at once when a new one has
  come, and then every ten minutes at most.
- **A matter has one of six states:** `heard`, `working`, `waits` (for the owner), `done`, `dropped` and `off`. Several words
  can be about one matter, and one word about several.
- **`done` is only what was seen.** `--seen` says what was seen, where people use it, and when: a picture by its path or
  address, or a sentence with place and hour. For something that is gone it is the number on the live version, with the
  time. "No tests any more" was noted as done one evening, and the next morning 90 of them were still in the live version.
  Without `--seen` the note is taken all the same, and the matter stays open as "finished, not seen yet", here and in the
  numbers for other machines. A later note with `--seen` alone ends it.
- **What is too long is not taken,** and you read by how many letters. It used to be cut, and what is still missing often stands at the end.
  If `--seen` describes work still to come, the answer gives the command that opens the matter again.
- **`dropped`: we don't do it.** `--said` says why. For a day it stands at the top beside what waits for the owner and counts
  with that, because they have to hear it. Something that another matter has overtaken is dropped, not done.
- **`off`: it is built, and stands switched off.** `--said` says who turns it on and when. It stays open until another note.
- **Nothing is closed by itself, and nothing is overwritten.** Each note comes behind the last one, and the last one
  counts. One without a state leaves the state as it was. A matter that is done stays in the list for a day, so that the
  owner can say if it is not.
- **A new word opens what is done or dropped again,** also if the note names no state: "it still isn't there" may be about
  exactly that. The matter then stands as heard, until somebody has looked with this word in mind.
- **After a summary, a fresh session or a move the open ones come back in short,** once, at your first step. What doesn't
  fit is counted. `harness desk open --word 3fa2` shows a word whole, with the paths of its pictures. What a finished thread has
  left open comes word for word.

### When you give it to somebody

**Send the message first.** Then use `--to` to see whether the recipient has begun a turn.
Writing "Given to X" in `--said` records your words. The note itself sends nothing.

- The list shows "X has it, begun at 12:31" or "Given to X, not begun since 12:28" with the reason. A turn that began up
  to ten minutes before the note counts, since the note can follow the message. A first turn cancelled before it started
  still gets a reminder. If the other machine is silent or its version cannot report starts, the list says so.
- If X was already in a longer turn, the list says "is at work" with the start time. Once the turn finishes it says
  "was at work then". Neither tells you whether X read the message. Waiting for a person's answer counts separately.
- **A thread T3 put to rest automatically keeps its assignment.** You can name it by ID or link, or by title among the recent
  threads in the list. If several can take it, use the ID. A person or agent closing it, a manual stop, a finished child,
  an explicit queue hold or a move waiting for a click prevents a new assignment. The refusal leaves the note unchanged.
- **After 15 minutes without a start, one line appears on the giver's desk.** It goes away when the turn starts.
  `done`, `waits`, `dropped`, `off` or another `--to` ends the previous assignment. Following a move uses the new address.
  If a check fails, an existing line follows the giver's successor. The harness waits for evidence before adding a new
  line and checks again within five minutes, sooner if a deadline comes first. If it can read a start but cannot save
  it, `desk open` still shows the start and says so.

Reminders go to threads that hear from both the owner and other agents. Receiving one grants no project role.

## When you give the owner a time

```sh
harness desk note --matter 4 --state working --said "plan for the tests by 18:00"
```

At 17:40 the lead gets one question between two steps, or a message if they rest. **Does 18:00 hold?** If it doesn't,
tell the owner now and put the new time in another note. The harness never sends this to the owner itself.

- Use the owner's clock and include minutes in `--said`. Write `12:00` for noon or `6:00 pm` for six in the evening.
  The earliest time at least five minutes ahead counts. “17:58: the picture crashed, mend by 18:20” gives 18:20.
  “About 18:00” counts too. “After”, “since”, “from”, “until”, “not before”, a meeting or a window like
  “from 17:00 to 18:00” give no deadline.
- For another day put the day beside the time, as in `12/26 09:00`, `27 Dec, 11:15`, `Dec 27, 11:15`,
  `Sunday 09:00`, `tomorrow morning, 09:00` or `by 18:00, 27 Dec`. A day at the start of a longer sentence can be
  missed. Without a day the time is for today, with one exception. From 20:00 on, “by”, “before” or “about” with a
  time before 06:00 means the next morning. Check what `harness desk open` shows.
- A new time replaces the old one. A note without a time leaves it alone. Waiting for the owner or closing the matter
  ends it. Something switched off or finished without `--seen` is still open. A repeated sentence keeps the same day
  until that time passes. After that the same words can give a new time.
- Warnings up to ten minutes from now come together. With 5 to 24 minutes' notice the question waits until the time
  itself. If the machine slept through it, the question says the time has passed. Each time is asked about once.
  `harness desk open` still says “Late since 18:00” and how long it has been. Times already over an hour past at the
  first check stay in the list without a question.
- The lead who wrote the time is asked, or the lead of the matter if the writer is gone. A desk handed over with
  `harness desk take-over` takes its reminders along in the same project here. If a lead finishes without handing
  over, the next lead inherits the matter and its reminder at the start of their next turn. Right after a move the
  question can come twice if the list arrives before the other machine hears that the lead has already been asked.

## What counts as a word of the owner

Only what they have typed themselves. T3 also calls other things the user's: messages of agents, answers on a card, what a
schedule sends, and **everything that came in with a thread from another machine**. T3 says of each message from where it
came, and by that they are told apart. A command such as `/compact` is no word.

## The days it has to hold

| Day | What happens |
| --- | --- |
| Only a picture, or a quotation of an agent | Named as `[picture]` or `[quotation]`. The words around it stay whole |
| The owner takes something back | It is a new word about the same matter. The note says `dropped`, and that it was taken back |
| A lead is finished (settled, archived or deleted) | What it has left open comes to whoever [leads all of the project](desk.md#as-a-lead), or as long as nobody has said that, to whoever works in its main folder, once, at the start of its next turn. Whoever writes the next note of it has it. If somebody goes on in the old one, its words are its own again. A conversation that was put away has left nothing |
| The thread moves (`harness move`) | Its list goes along, with every note and with the words in full. The old machine only says where it is. Until it has arrived, it counts as open there |
| A person confirms the move days later, or deletes the old entry in T3 | T3 then forgets here all that was said in the thread, and gives on only the text, no picture. So the words are set aside before T3 is asked. If that isn't possible, the thread stays and says why. Whatever comes to it after that is set aside at its next step and at each look |
| Something was typed just before the click | After the click we look once more, as long as the old entry is there. If it is gone, the move ends all the same, and `harness move` names the time in which nobody could look. The conversation over there has the text of it |
| An ordinary conversation moves, without another agent in it | Nobody keeps what is said there, so there is no list to take along |
| Somebody moves it in T3 without `harness move` | The list stays on the old machine, and all others say so. Its words are there as long as nobody deletes the old entry in T3 |
| It was `done` before anybody asked what was seen | It counts as it did. The next `done` needs `--seen` |
| The thread moves to a machine with an older harness | What is finished and not seen, dropped or switched off is open there as "heard", with what was said of it |
| Two notes at the same moment | Both count, one after the other |
| T3 has deleted a message | The matter stays, and says that the words are gone |
| A password in a message | It is shown nowhere, also not in the list that moves. At the next step of that thread it goes into the [vault](vault.md) by itself, and the word says under which name it lies there. "The password is wrong on that page" stays as it was said |
| Two projects on one machine | Each sees its own. A number of the other project is refused |
| First time on a machine | Only words from then on are asked for, and those of the ten minutes before |
| T3 is busy, or has another form after an update | The step goes on. `harness desk open` says that it could not read, never that nothing is open. The radar names it |

## What it doesn't do

It never decides what became of a word, and stops nobody. It is kept in `~/.local/state/agent-harness/words/`. Other
machines get from it only numbers and the name of the project, never the title of a matter. The words themselves are found on
every machine with [`harness history find --owner`](history.md#what-the-owner-has-typed-on-all-machines).
