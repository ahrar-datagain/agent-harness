# Who mends an older fault

What was wrong in the version that the work began from goes under `## OLDER` in a [reading](readings.md).
Each fault gets a number. The piece under review can go on.

```
## OLDER

### HIGH: a cancelled order still counts in the total
Where: `app/orders.py:74` in 0123456789ab
When: an order is cancelled after the first count
```

Give the commit **the work began from**. Add `With:` and a ticket or commit when another piece has brought
the fault and has yet to go live. Give each fault its own heading, place and real example.

The harness reads new replies and messages from agents to other threads. On its first look it goes back one day.
The sender is the reader. A first message, a quotation, a block of code or a form with blanks gives nobody work.
When neither the named version nor the live one has that place, the list shows the thread and what was missing.

## Read the list

```sh
harness older
harness older --all
harness older --json
harness older --days 7
```

The first line counts open faults, critical ones and those past their day, and gives the age of the oldest.
Below it are the groups, who has each fault and what still waits for a mender. `--all` shows the faults of
lesser weight too. The daily counts run from 21:00 to 21:00 on the owner's clock. A fault that comes back
counts as new again. A repair counts when it is live.

A change of name or file keeps the same place when the lines around the fault identify it. When they do
not, the list says its place is gone. Check whether the fault is gone too. Passing on the same report counts
once. When a match is uncertain both numbers stay. Where no function is named the places must be within
40 lines of one another.

## Put related faults together

The first choice is the group of that function, even a group closed less than 30 days ago. The next choice
is the open group with the most open lines in that file. The rest wait together under their lead.
Three open lines in one file leave that collection together. A name and a cause tell the next reader
what the group means. If the lines only happen to be near one another, say that in the cause.

```sh
harness older group 3fa1b2c4 77b0c1d2 --new "Cancelled orders still count"
harness older group 3fa1b2c4 --to 91fce024
harness older group 91fce024 --cause "The count reads the old state" --name "Cancelled orders still count" --under EX-17
harness older group 91fce024 --cause "The count reads the old state" --explains 3fa1b2c4 77b0c1d2
harness older ticket 3fa1b2c4
harness older ticket 3fa1b2c4 EX-24
```

With `--explains` the other open faults leave this group. The answer says where each went.
Without it they stay. The ticket belongs to the group. Without a key the ticket command suggests open tickets.
Giving a key puts the fault on that ticket and remembers the choice for its group.

## Bring in an earlier reading

Run `harness older add FILE` in the repository. A file can hold the findings alone, or one group as below.
Leave out `Ticket:` when no ticket exists. Reading the same file twice adds nothing.

```
# Cancelled orders still count
Cause: the count reads the old state
Under: EX-17
Ticket: EX-24

### HIGH: the total includes a cancelled order
Where: `app/orders.py:74` in 0123456789ab
When: an order is cancelled after the first count
From: the first reading, line 19
```

## On the board

Each group has one ticket at Colophon. It says what the faults have in common, which agent has them and until when. Its lines are
the faults of the group, the heaviest first, and within a weight as they came. The title of a line is what goes wrong. Its note
has the place, the day on which it happens and where it was found. **A line is ticked when its repair is live, or when there was no fault**, and
its note says which. The ticket closes with its last line and opens again when a fault comes back. Nobody writes there by hand, and
nothing has to be switched on. A change is on the board within ten minutes.

- **The ticket opens by itself, once**, as soon as a group has an open line. It stands under the subject that `--under` names.
  Where the project asks for a subject and none is named yet, it waits under "Older faults, not looked through yet".
- **A ticket that is there already** goes on with `harness older ticket ID KEY`. The lines go there. A ticket that was opened for
  the group before closes and says where they are now.
- **What somebody else has set stays:** a title, a day, an agent, words in the text, a tick, a line taken off. The program changes
  only what it has written itself, and `harness older` says where it leaves something alone. Your own lines in the ticket are
  safe too. As long as one of them is open the ticket stays open.
- **A ticket that a person has closed or moved stays there.** One that an agent has moved to another open step goes on as usual.
- **A line with a private name or a key in it** stands there as "a line that may not be shown" with its ID. `harness older` says
  which rule it has met.
- **Outcomes that the project gives to every ticket** are ticked when the ticket closes. The note names the readers who said GO to
  the repairs, and says of how many lines no reading was found. If an outcome asks for a proof or for a person's yes, the ticket
  stays open, and the list says so.
- A repository without a project at Colophon has no tickets. The list says so, and nothing else changes.

**One machine writes all tickets, and only one that has the list of private names,** because a reader's sentence can have the name
of a client in it. It writes them for the groups of all machines, and each list shows what it has to say. If no machine that has
been heard from has that list, nobody writes, and the list says so at its top. If Colophon doesn't answer, it tries again later, at least once an
hour, and the list says since when. After an hour the one who leads the harness hears of it, once.
