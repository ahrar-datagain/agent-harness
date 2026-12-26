# What became of each word of the owner

**T3 keeps whatever the owner types. Nobody kept what became of it.** On 22 December 2026 the owner asked for something in
one line. Eight summaries and 960 messages later they had to ask: "did you forget?" In five days that lead got 277 messages
from the owner and lost its memory 56 times. A summary mostly keeps the words, never the pictures, and never which of them
are done.

So a lead writes down what became of them, in one short command. Nothing is copied: a word is known by its thread and its
time, and its text is read from T3.

## "What is open?"

```sh
harness desk open                 # what waits for the owner first, then what is being worked on, heard, and done since yesterday
harness desk open --full          # every word in full
harness desk open --word 3fa2     # all of one word
harness desk open --words 20      # the last 20 of this thread, also from before anybody kept this
```

It answers in any thread of the project. An agent that the owner asks tells them the list in plain words. A session begins
with one line about it if anything is open. **The list stays on the machine of its thread.** Any other machine says how
much is open, and in which thread the list is.

## As a lead

```sh
harness desk note 3fa2 91bc --matter "The slow list" --state working --said "a writer is at it"
harness desk note --matter 4 --state done --said "live since 10:40"
harness desk note 77d0 --matter 4                 # one more word about the same matter
harness desk note 1e5a,0c42 --nothing             # "yes" and "go on" need no matter
```

- **`3fa2` is the short name of a word.** Between two steps you read which ones have no note yet: at once when a new one has
  come, and then every ten minutes at most.
- **A matter has one of four states:** `heard`, `working`, `waits` (for the owner) and `done`. Several words can be about one
  matter, and one word about several.
- **Nothing is closed by itself, and nothing is overwritten.** Each note comes behind the last one, and the last one
  counts. A matter that is done stays in the list for a day, so that the owner can say if it is not. Then a note opens it
  again.
- **After a summary, a fresh session or a move the open ones come back word for word,** once, at your first step. A picture
  comes with the path of its file. What doesn't fit is counted, never cut in the middle.

Nobody enrols. A lead is a thread to which both the owner and other agents write. An ordinary conversation hears nothing.

## What counts as a word of the owner

Only what they have typed themselves. T3 also calls other things the user's: messages of agents, answers on a card, what a
schedule sends, and **everything that came in with a thread from another machine**. T3 says of each message from where it
came, and by that they are told apart. A command such as `/compact` is no word.

## The days it has to hold

| Day | What happens |
| --- | --- |
| Only a picture, or a quotation of an agent | Named as `[picture]` or `[quotation]`. The words around it stay whole |
| The owner takes something back | It is a new word about the same matter. The note says that it was taken back |
| A lead is finished (settled, archived or deleted) | What it has left open comes to whoever leads in the main folder of the project, once, at the start of its next turn. Whoever writes the next note of it has it. If somebody goes on in the old one, its words are its own again. A conversation that was put away has left nothing |
| The thread moves (`harness move`) | Its list goes along, with every note and with the words in full. The old machine only says where it is. Until it has arrived, it counts as open there |
| A person confirms the move days later, or deletes the old entry in T3 | T3 then forgets here all that was said in the thread, and gives on only the text, no picture. So the words are set aside before T3 is asked. If that isn't possible, the thread stays and says why. Whatever comes to it after that is set aside at its next step and at each look |
| Something was typed just before the click | After the click we look once more, as long as the old entry is there. If it is gone, the move ends all the same, and `harness move` names the time in which nobody could look. The conversation over there has the text of it |
| An ordinary conversation moves, without another agent in it | Nobody keeps what is said there, so there is no list to take along |
| Somebody moves it in T3 without `harness move` | The list stays on the old machine, and all others say so. Its words are there as long as nobody deletes the old entry in T3 |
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
