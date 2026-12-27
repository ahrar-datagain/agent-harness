# Work with several agents

T3 knows who gave a thread its work, and the machines tell each other. So a
line that an agent puts on the desk reaches its lead on any machine, and
nobody passes it on.

## On a new request

- Answer a question from the relevant facts. Do not turn it into a new job.
- A clarification, correction or pause changes the existing work. Send it to
  the thread that has the work. Do not open another one for it.
- For a distinct outcome, run `harness work place "OUTCOME" --files PATH` first.
  If somebody already has it, write to them. A real collision is settled with
  whoever holds the file, with a copy to the lead only if something was decided.
- Work belongs to one ticket. `harness work add FILE` says for each thing that was
  found into which ticket it belongs, and files nothing yet. The same with
  `--to TICKET` puts it there as lines. `colophon work list TICKET` shows them.
  If one piece has to wait for another, say so in both tickets.
- A local prototype, a merged change, a live deployment and a verified user
  outcome are different milestones. Name each with its revision and evidence.

## Before assigning

Give the worker the desired outcome, the owner's own words, actual constraints
and evidence. Separate the owner's requirement from an engineering choice.
Avoid prescribing the size of the fix. Record the contrary case and the
observation that would change the recommendation.
Ask what must remain true for the user, what produces the result, who
reads it next and how to disprove an attractive explanation. Give the
investigator room to recommend retirement, a local change or a redesign.
An edit boundary coordinates writers. It cannot settle the technical finding.

An uncertain launch stays unresolved until you verify it at the host. Follow
the [host rules](hosts/t3-code.md).

## While working

| As an agent | Command |
| --- | --- |
| What holds now | `harness desk say "..."` |
| It is finished | `harness desk say "..." --ready`, with the four sentences it asks for |
| I need a decision | `harness desk say --word "QUESTION?" --until-then "WHAT I DO"` |
| I can't go on | `harness desk say --stuck "WHY"` |
| Something the others rely on is wrong | `harness desk say --dont "WHAT"`, for a piece with `--unit` and `--to` |

| As a lead | Command |
| --- | --- |
| Answer a question or lift a don't | `harness desk answer ID "..."` |
| A line is dealt with | `harness desk take UNIT` |
| Who reads what is ready | `harness desk plan --reader any`, for whoever has room, or a TARGET |

- Only a question, being stuck or a don't also needs a message. The desk
  prints it ready to send. Everything else is read at the next break.
- When a fact changes that others build on, write to each of them once, with
  the source and what it changes for them. Do not infer from a sent message
  that somebody has applied it. Look at their next line or commit.
- What everybody should still know next week is a note: `harness memory add
  --type project --name SHORT-NAME --description "ONE LINE" --body-file FILE`,
  for all machines with `--scope machine`. `harness memory find QUESTION` finds it
  again.
- Whoever reads finished work comes from another provider, and gives a first
  view before reading the author's conclusion. The verdict comes back to the
  writer by itself.
- Reconcile an unknown result where it should have arrived before you repeat
  anything. Approval, delivery, applied work, review and release are separate.

## At handover

A due or preparing lead stops taking new commitments. Existing workers keep
their own assignments. The successor reads the page that the old lead has
written, runs `harness desk take-over THREAD` once, checks each open item and
running job against what is there now, and says in a message what is missing. Keep observing the same job IDs. Take
over cleanup duties and open disagreements by name. Never transfer a personal
approval or silently redirect a private reply.
