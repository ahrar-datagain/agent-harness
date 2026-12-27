# The graph of the work

**`harness desk graph` says in one screen what is going on in a project.** Every piece that isn't finished stands under its ticket, with who
works on it, how far it is, what it waits for, and what comes next and who does that. What waits for the person stands on top, and what
went live today below. A lead who has just begun reads it instead of ten other looks.

```sh
harness desk graph                 # the project of this folder, at most 60 lines, the rest by number
harness desk graph PROJECT --all   # another one, by its name in T3, and every piece
harness desk graph --json          # the same as data, `work` and `live`
```

Nobody keeps it. It is worked out each time from what is said and seen anyway, and no model is asked. How often a store, Git and Colophon
are asked doesn't depend on how many pieces there are. What is wrong in it is wrong in one of these places, and is put right there.

## What each word means

| Word | When |
|---|---|
| building | Its thread has a turn. If its record (`.lane/PIECE.md`) has a ticked list, the first open step comes next |
| waits | It is handed in and nobody has it yet, its ticket needs another one first, its thread rests or was stopped, or a person has to answer. What for stands behind it |
| reading | A reader has the commit. The round is the reader's |
| repair | The reader said FIX. The writer repairs, and hands it in for the next round |
| ready | The reader said GO, or nobody has to read it. Its lead puts it on the main line |
| going live | It is on the main line, and doesn't run yet. Only where the project says how to see what runs (`seen` in `[live]`) |
| stuck | Its last turn ended with an error, its account is empty, or it has said so itself |

- **alive, quiet, stuck** is about the thread: it has a turn or had one in the last ten minutes, it rests, or it can't go on.
- **When a piece leaves the graph:** its commit is on the live line, also if a lead has put it together anew. Then at least half of the lines that
  its own commits added stand there. Of 40 hand-ins of one day those that had landed had 63 % and more, all others 9 % and less.
  Files that the line has deleted since don't count. When it came there is the time of the first commit after the hand-in that has most
  of its files.
- **On the line, and nobody can see here whether it runs:** that stands on top, with the names of today. It is no open piece, and not live either.
- **Who rests** is only an open piece if something says so: its last word lies unread on the desk, a step of its record is open, or it has
  changed what isn't on the line yet. Whoever has rested for half a day without a word is only counted.
- **What was handed in long ago** (a day with a verdict, half a day without one) and is nowhere on the line is only counted as well, by name.

## The links

| Link | Comes from | Holds back |
|---|---|---|
| `needs` | the ticket: another one blocks it and isn't done, in whichever project. Colophon is asked about all tickets of the graph at once, and if it doesn't answer, that stands on top | yes |
| `after` | Git: it has the commits of the other piece. Only the nearest one is named | no |
| `same files` | the list of who changes what ([who works where](neighbours.md)). Only the three with the most in common, and nothing that more than three change | no |
| `part of` | T3: the thread has its work from the other one | no |

## Where to look

Run it where the lead of the project works. That machine has the commits of all pieces. Another one says on top which commits it doesn't
have, because it can't see whether those have landed.

What Git was asked about two commits is kept in `graph/stands.json` in the state folder of the harness. It is only there so that the same lines
aren't compared every minute, and can be deleted at any time.

`packages/harness-core/src/harness_core/work_graph.py` works it out, and `harness_cli/graph.py` is the command.
