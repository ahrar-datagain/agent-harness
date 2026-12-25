# Where else does it have to hold?

A rule is written at the doors that somebody thought of. `harness reach` shows the doors that are most like those, before
anybody else reads your work.

```sh
harness reach                        # everything on this branch since it left the published line
harness reach BASE..TIP              # the commits of one piece. Best where a branch stands on somebody else's work
harness reach BASE..TIP --top 40     # more than the first 20
harness reach BASE..TIP --json
```

It reads commits and changes nothing. Open files don't count, and the answer says how many there are. In a repository with
48,000 functions it takes about four seconds.

## What you read

```text
1 commit since 975b167c77: 16 places changed in 7 files, compared with 48,552 others in 1,715 files.
New in several of them, probably your rule: with_their_own (5)

You haven't changed these 20, and they are most like what you have changed. Does your rule have to hold there too?
  1. app/routes/payments.py:6121  execute_core
     like auto_issue_one, both have sap_auth_required, required_stale. Doesn't have with_their_own.
```

- **A place** is a function, a method, a class without its methods, or a value at the top of a file.
- **Your rule** is worked out: what several changed places call now and didn't name before. If it isn't your rule, look at what the
  places have in common instead.
- **"Doesn't have"** is a question and no finding. The place can do the same in another way, or not need it.

**What to do with it:** open each place and ask whether your rule has to hold there. If you leave one out because another piece
will do it, say so to whoever reads your work.

## How good it is

Measured on 12/25/2026 in a large project, on repairs that had to be made after somebody had read a piece. For each of 170 pieces
the first such repair was taken. The list was made from the piece alone, as it was before the reading.

| | |
| --- | --- |
| Repairs that had to touch a place which the piece had not changed | 85 of 170 |
| Of the 40 of these that nothing was tuned on: at least one such place among the first 20 | **19, about half** |
| The same among the first 10 | 14 |
| The list of another piece, among the first 20 | 7 of 100 |
| Of all such places, how many stood among the first 20 | 14 of 100 |
| The new rule was worked out | in 32 of 40 |

So the list is worth the few minutes, and it is **never a reason to stop looking**. It is best for a small piece: with up to 20
changed places it hit in 10 of 16, with 21 to 100 in 7 of 17, with more than 100 in 2 of 7. For such a large one the answer says before
the list that it is of little use. Don't work through it, name the commits of one piece instead.

## What it can't see

- **Text of its own:** queries, templates and settings in files that are no program, other repositories, and other languages. It
  reads Python, TypeScript and JavaScript.
- **A place without a rare name in common,** such as one more table that nobody thought of.
- **What two answers tell together,** and what is wrong inside a place that you have changed yourself. In the other half of the
  repairs above it was that.
- Tests are left out on purpose.

## For whoever changes the order

Four signs are added: relatives of each changed place, rare names of all changed places together, names in the changed lines, and
who calls a changed place. A place in a changed file counts a little more. The weights and limits in `reach.py` were chosen on the
pieces with an even number, and the figures above come from those with an odd one. Whoever changes a weight measures again, and
writes the new figures here.
