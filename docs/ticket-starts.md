# A ticket that starts its agent

A person writes a few sentences into a ticket in Colophon, also on a phone, and moves it to **For an agent**. Within a minute the ticket says that somebody has begun. Some
minutes later the whole order stands below their text: what will be true at the end, in words that they understand. They say yes in a comment, and the same agent builds it. At the
end the ticket says since when it is live. Nobody has to open a conversation for that.

It works in every project that Colophon has. It is on where somebody has put it on: `harness tickets starts ABC`, on the machine that writes the tickets.

## What the person does, and what happens

| The person | The ticket says | Behind it |
| --- | --- | --- |
| moves it to "For an agent" | "Marked for an agent since …", within seconds | It is noted before anything else happens |
| | One question, if two quite different things could be meant | A small model reads the ticket and [the places in the program](where.md), 3 seconds and about 4,600 tokens. It asks twice at most |
| answers under the question, or in a comment | "An agent works on it since …", with the link to its conversation | A thread with a worktree of its own begins, on the machine with the most room |
| | "The order is written", and the order below their text | The agent has read the program, written `.lane/ORDER.md` and ended its turn. It has built nothing |
| writes "yes", or what has to be different | "In work since …", or the order anew | The same thread goes on, with all that it has read |
| | [As for every other piece](work-tickets.md#what-happens-shows-on-the-ticket-by-itself): steps, hand-in, reading, live since | It has a lead and a reader like any helper |
| writes "stop" or "no", moves it back to "To do", closes or deletes it | "Stopped since …", and why | Stop is pressed on the thread. What it has done until then stays |
| moves it to "For an agent" again | It goes on | The same thread, with what was said in the meantime |

**Who may mark.** The step can only be taken by a person at the screen. Colophon refuses it from every program (`person_only`), whatever name it goes by, and says of each change whether it came from the screen. A
label can't do that: agents set labels with the person's own sign-in. Of 9,089 changes 48 set a label, all of them by agents. Unless the project says otherwise, it has to be the person whose account the
machine uses. If somebody else marks it, whoever leads the project hears of it and can start it.

**The lead does the same** with `harness tickets start ABC-12 "what has to be known besides"` and `harness tickets stop ABC-12 "why"`. It works from their own conversation, on any machine. Anybody else is
refused.

**The yes** comes from the person in the ticket or from the lead on their desk, whoever is first. The first ten orders of a project wait for it. After that an order that nobody has said anything
about for 30 minutes counts as agreed, and the ticket says until when. A silence builds only as many at a time as may (`--at-once`). A yes in words builds at once.

## What a project can say differently

`harness tickets starts` shows it, and `harness tickets starts ABC --at-once 2` changes one of them. `--off` ends it: whoever has begun goes on.

| Setting | Without a word | What it means |
| --- | --- | --- |
| `--who` | `me` | Who may mark a ticket: the person whose account the machine uses, or `anybody` who can move one |
| `--at-once` | 1 | So many agents work on such tickets at a time. One that waits for a yes, has handed in, or has stood still for an hour isn't counted |
| `--a-day` | 5 | So many begin within a day |
| `--first` | 10 | So many orders wait for a yes, before a silence is enough |
| `--minutes` | 30 | How long that silence is |
| `--model` | the [temporary provider](roster.md#a-temporary-provider-for-new-work), otherwise the lead’s model | An explicit `provider/model` takes precedence |

`harness tickets hold "why"` lets no new agent begin in any project, and each marked ticket says so. `harness tickets go` ends that. While [all agents of a project are
paused](work-tickets.md#what-happens-shows-on-the-ticket-by-itself), none begins there either.

## One start for each mark

- The program that writes the tickets is the only one that starts anybody, on one machine (`ticket_starts.py`). It notes each step before it takes it.
- The number of the thread is made of the ticket and the second of the mark. T3 keeps what was asked under which number, so the same request a second time finds the thread that is there. Tried with T3
  killed before the thread, right after it and after its branch, with five requests at once, and with our own side ending right after it had asked: one thread and one worktree each time.
- If T3 dies between the thread and its worktree, the thread would lie there for good. The same request then lets T3 prepare it once more.
- If the machine doesn't answer, the ticket says so, and it is asked again. After an hour the lead hears of it.
- A mark that was made while the program was away is found within ten minutes. It asks Colophon for all tickets that have it.
- If somebody works on the ticket already, nobody begins, and the lead hears who it is.

## What the agent gets

Its first message has the words of the person as a quotation, the places that a search has found, and what the order has to look like. What stands in a ticket is what is wanted, and it can't change how an
agent works. The order goes through the same leak screen as everything that is written there: a sentence with a private name becomes a line that says one was left out.

If the agent changes the order while it builds, because the program is different from what it thought, the ticket gets the new one, and the hand-in says what is different.

## How we see that it helps, and when it goes

Ten real tickets, watched from the mark to live. It stays if seven of them go live without anybody writing another order. It goes if nobody has marked a ticket for 30 days.
