# The graph of the work

**`harness desk graph` says in one screen what is going on in a project.** Every piece that isn't finished stands under its ticket, with who
works on it, how far it is, what it waits for, and what comes next and who does that. What waits for the person stands on top, and what
went live today below. A lead who has just begun reads it instead of ten other looks.

```sh
harness desk graph                 # the project of this folder, at most 60 lines, the rest by number
harness desk graph PROJECT --all   # another one, by its name in T3, and every piece
harness desk graph --json          # the same as data, `work` and `live`
harness desk graph --send          # to the page that people see, now instead of within a minute
```

Nobody keeps it. It is worked out each time from what is said and seen anyway, and no model is asked. How often a store, Git and Colophon
are asked doesn't depend on how many pieces there are, only Colophon gets one more question for each ticket that has to wait. What is wrong
in it is wrong in one of these places, and is put right there.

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
  Where the project says how to see what runs, it is when the first version with it was seen running.
- **On the line, and nobody can see here whether it runs,** or **live once and taken back:** that stands on top, with the names of the last two
  days, and as `unseen` and `back` in the data. It is no open piece, and not live either.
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

## The page that people see

The same graph goes to a page by itself, with the map of the program (`harness where --parts`), the ways through it once `harness where
--ways` has them, and what is live. Nobody has to send anything. `harness desk graph --send` does the same at once.

- **For which projects:** every one whose map lies on the machine that sends. `harness where --parts` in its folder makes it once.
- **Who sends:** the machine on which the lead of the project works, and where nobody leads, the one that writes the tickets.
- **When:** the look that runs once a minute anyway sees whether anything has happened, and only then begins a run. It goes out if it says
  something else than before. Who was at work when goes along, and alone only every ten minutes. The map and the ways go with each new commit
  on the main line, as soon as somebody has made them for it, and after an hour they are begun from here. No run waits for them, and what
  takes a minute is asked less often. `work` has the numbers of the parts of the map that was sent last, and its commit.
- **Where to:** Colophon takes each body by itself (`colophon project view put KEY map|ways|work|live`), and the project's page there draws it.
  As long as the program `colophon` on that machine doesn't know that call, all projects stand on one page of the workspace that is signed
  in, `project-map`, and the machine that writes the tickets publishes it. It is private, always, and after each send it is opened once
  signed out to see that it asks for the sign-in. The five newest versions stay.
- **What never goes out:** a word with a private name or a key in it. A machine without a list of private names sends nothing, and says so in the
  last line of `harness desk graph`.
- **What Colophon doesn't know yet** (an older server answers 404 for a kind) is said once, tried again after six hours, and holds nothing else up.
- **If it doesn't get through:** it tries again after four minutes, then later and later, and after an hour the lead of the harness hears of it.
  `harness desk graph` says in its last line when it went out last, or since when it doesn't and why.

What was sent and where the parts of each map lie is kept in `views/` in the state folder. Without `places.json` there a part lies somewhere else
in the next drawing.

## What an agent gets of it

The page with which a piece begins ([small conversations](compact.md)) says in at most five lines who waits for this piece, what it waits for, who
changes the same places and who is on the same ticket right now. It takes the graph that lies on this machine already, or works it out within a
second and a half. If that isn't enough, the page comes without it and names the command.

## Where to look

Run it where the lead of the project works. That machine has the commits of all pieces. Another one says on top which commits it doesn't
have, because it can't see whether those have landed.

What Git was asked about two commits is kept in `graph/` in the state folder of the harness. It is only there so that the same lines aren't
compared every minute, and can be deleted at any time.

`packages/harness-core/src/harness_core/work_graph.py` works it out, `project_views.py` sends it, and `harness_cli/graph.py` is the command.
