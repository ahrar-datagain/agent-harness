# The main ways: the old version beside the new one

A project names what people do with it every day. Before a version goes live, the harness does all of that on the version that is live
and on the new one, and says what is different and whether anybody had asked for it.

```sh
harness ways                              # the ways of this project, and how each came out last
harness ways run                          # what is live against HEAD
harness ways run NAME --old COMMIT --new COMMIT
harness ways run --wish "…"               # the words of whoever asked. Otherwise the tickets and commits say it
harness ways run --keep FOLDER            # everything that came out, to look at
harness ways last                         # every line that was different in the last run, and what was said of it
harness ways last COMMIT                  # the last run with this one as the new version, if others have gone theirs since
harness ways try BASE..TIP                # both versions, ready to be used by hand, and what the new one answers differently
```

It ends with 1 if something is different that nobody asked for, or a way fails that didn't fail before. Programs call
`harness_core.ways.run(root, old, new, wish)`.

## Name the ways

In the project's `.harness.toml`:

```toml
[live]
seen = "curl -fsS https://example.org/version"   # prints the commit that is live. Without it: the main line at origin

[ways]                                           # three to twenty, each a name and one command
build = "npm ci && npm run build"                # once for each version, if it needs that
start = "scripts/start-a-copy"                   # only for a program that has to run
import-to-export = "scripts/way-import-export"
change-a-setting = "scripts/way-setting"
pictures = ["change-a-setting"]                  # only a way that uses invented data throughout

[ways.room]                                      # what one copy needs. This is what holds without it
cores = 2
memory = 4                                       # GB
limit = "10m"                                    # for the start and for each way
needs = ["docker"]                               # what a machine has to be able to do, in small letters. Without this line any may be asked
wait = "2m"                                      # so long for room, then they go without it. Without this line they never do
```

- **A way does what a person does, from beginning to end,** and leaves in `$OUT` what came out: answers, files, the text of a screen.
  It writes no expected value anywhere and checks nothing. Its end code counts.
- **`start` stays in the foreground** and serves on `$PORT`. The ways reach it at `$AT` and share its `$DATA`, one after another.
  Without `start` each way has an empty home of its own, and several go at the same time. If it ends, what it has left running gets ten
  seconds to answer, and nobody waits for the rest of the limit.
- **`start` puts away what it has begun elsewhere,** such as a container, when it gets SIGTERM. It gets that also if somebody ends the run,
  and has ten seconds for it.
- **What a way needs of your settings stands in its command,** such as `DOCKER_HOST`. No setting of yours gets there by itself, because it
  can be a key or lead to a live system.
- **Each version brings its own ways,** because both are laid out from their commits. A command that changes is changed in the same
  commit as its way, and the result says that the way is another one.
- Here the `lands` way also runs the [hourly cleanup](parity.md#what-cleaning-up-removes) on two finished threads, one with an unsaved file, and shows which checkouts remain.
- **Which ones?** `harness ways` shows a project without ways [those that are found in its code](where.md#the-ways-through-a-program), each with its
  doors in order, and what its agents ran most often. In a project with ways it says in one line which of the found ones no run goes: none of the
  scripts names half of its doors. Take what would be missed first if it broke tomorrow. An import, an export and a setting say more than ten small calls.

What it finds depends on the ways: whatever they don't touch, nobody compares. Faults that need a special case, such as two at the same
moment or a very large number, stay with [the reader](readings.md). What it found in the history of two projects stands in
[the plan](plan-background.md#8-the-main-ways-keep-working-old-beside-new).

**What it costs:** the build, then three times the longest way, five times if something is different. In both projects that was 35 to 45
seconds from the call to the verdict, about ten of them for the journey, and about 100 seconds if something is wrong, because a second machine has to say
so too. A question to the model takes about 2,000 tokens. If nothing is different, it costs none.

## Pictures of changed steps

Naming a way in `pictures` is the project's promise that it uses **only invented data**, including the account, the page around it and
anything it opens. Leave it out if there is any doubt. Only names in both versions and the current project get `$PICTURES`, the path
`$OUT/pictures`. Without it, take no pictures. The runner reserves that folder even with `--keep`.

At each settled step write a browser PNG there, such as `Changing the language.png`. Use a different, stable name for each step. Hold the
size, time zone and clock still, let fonts and loading finish, and hide the cursor and animations. Skip a failed picture and carry on.
Write the total seconds spent on capture to `$PICTURES/seconds` to leave them out of the timing comparison.

The worker compares rows, ignoring places that changed between the two old runs. Pictures cannot call a model, request another run or
change the verdict. Up to twelve pairs with the most changed rows come back with the answer. The private copies and the list of changed rows expire after three days.
`harness ways last --json` gives the largest changed range and counts, including `left_out`. A named way that left no pictures has
a note instead of a count. The files lie beside the run record in `ways/pictures/PROJECT-RUN/` under the harness state directory.
PROJECT is the record filename without `.json`, RUN is `pictures.id`. Each pair has `ID-before.png`, `ID-now.png` and `ID.json`.
The latter lists all changed stretches as the first and past-last row before, then the first and past-last row now, counting from zero.

For a version with several changes, put the files the page uses in `Changing the language.txt` beside its picture, one repository-relative
path per line. The change page calls `ways_pictures.pairs(root, run, changes)` once with **all** the changes and their files. If exactly
one changed a file the page uses, that change gets the pair. Otherwise the record says why nobody gets it. A single change gets all pairs. Pass
`record=False` for a read-only preview.

## Both versions, to use by hand

`harness ways try BASE..TIP` lays out both versions and leaves them to whoever wants to use them, above all to [the reader of a piece](readings.md).
It prints three commands, `use old`, `use new` and `use after` (the new version on what the old one has left), and which of the main ways came out
differently. For this repository that takes half a minute, or a whole one the first time. If the newer version has no
way `real` yet, all its ways are gone instead, and that took two.

- **Each version is built and has a home of its own.** Its code lies there with Git, and what is published there is the version before. A program with
  `start` is started by whoever uses it.
- **Nothing that runs there changes anything outside of it,** so deleting, landing and sending can be tried as well. Linux sees to that, and on another
  system the command says that it can't. No sign-in of yours is in there and no way to another machine, only the open web.
- **A way with the name `real` goes alone.** It first puts a copy of what is really there into its home. Ours is `ways/real.py`: the lists of this
  machine, the last 200 threads of the project, its newest map and another machine, which is played. Then it asks what agents ask every day.
- **`real` is also one of the main ways,** so a version that gives another answer to such a question doesn't go live if nobody has asked for that.
  On 29 December one had passed its reader and showed every other machine as away.
- **A commit that only another machine has comes here first.** What nobody has used for an hour goes by itself.

## Where they go

**On whichever machine has room now,** both versions on the same one, [as every run that may go anywhere](room.md#wherever-there-is-room). A version that is to
[go live](live.md) goes before everything else that waits there. The ways travel only by what stands in the two commits, together with the part of the harness that goes and compares them. So the
machine there needs no checkout, no harness and nothing of what came out before, and the answer comes back with any changed pictures.

- **What fails or is different counts only when a second machine says the same,** and of the same difference. One machine alone may lack a
  program or a database, or somebody else keeps it busy. If nothing is wrong on the second one, that counts, and the line below the way says
  what the first one had. That holds also for this machine if it is the most idle one and goes them first.
- **If no two of three others agree, they go here,** for example because the old version can't be gone on any of them. They also go here where the settings name no other machine for this project, if none
  gets room within 15 minutes, or if a version can't travel, such as one with a submodule. The first line of the answer names the machines, or why it was this one.
- **With `wait` nobody holds up a version.** Each look waits only so long for the others and for this machine. Then the ways go here all the same, one copy after the
  other, with the weight of any other service: also while others use the processors or the disk, or [hold the pause](room.md#let-another-project-go-first). Only memory and
  disk space have to be free. It is said with "started without room after 2 min".
- **A way that fails or puts out something else on one machine and not on the other stops nothing** and wakes nobody. It stays in the record of the version.
  That it only took longer there stays below the way.
- **The programs of a way** are looked for in `~/.local/bin` of that machine, in its usual places, and then in `~/.cargo/bin`, `~/go/bin`
  and `/opt/homebrew/bin`. No service and no journey has the path of anybody's shell.
- **A program that only some machines have** costs up to three journeys each time, about ten seconds each, unless `needs` names it. That is a
  word of yours, which a machine has to have in the [`can` of its `[room]`](room.md#what-a-machine-has-to-be-able-to-do-and-what-comes-back).
  Better is to have the program on two of the others as well.

## What happens in a run

1. Both commits are laid out in the harness's own folder, outside every checkout, and built. Nothing reaches the live system, and
   nothing of the caller's settings, keys or home gets there.
2. Every way goes twice on the old version and once on the new one, side by side as far as [there is room](#where-they-go).
3. **What differs between the two old runs doesn't count,** at exactly that place: a time in a line, a field in an answer, a line that is
   there only sometimes. Text, JSON and CSV are compared by line, field and word, spreadsheets, documents and PDF by their text.
   Nothing is left out because of how it looks, an ID or a check sum neither. A line that is there only sometimes goes word by word like
   any other: what it says the same each time has to stay. A number that only one of the old runs had, or a single word that is another one
   each time, is left out if the new runs don't agree on it either. Names of files and keys of an answer that are drawn each time are one
   name, and what is behind them is compared.
4. **What is left has to come a second time.** Only then is a third old and a second new run needed. It is the same thing again if it is about the
   same words of a line, the same line that is gone or the same kind of a new one, also in a new file that has another number in its name, or if
   it has the same words elsewhere and the old version doesn't move those around. What came only once is named below the way.
5. A model gets these differences with the words of the wish and the commits. "Meant" counts only with a copy of the words it rests
   on, and the program looks whether they are there. If nothing is different, nobody is asked.
6. What is wrong is gone [once more on a second machine](#where-they-go), and only then it counts.
7. Whatever was started is ended, and every folder goes.

| A line says | |
| --- | --- |
| `same` | nothing is different |
| `different, as asked` | and the words that ask for it |
| `DIFFERENT, NOBODY ASKED FOR IT` | the shortest piece, old and new, and why |
| `FAILS NOW, DIDN'T BEFORE` | and what it said |
| `failed before too` | so nobody can compare it |

A way that takes more than half as long again, and more than a second longer, is different too. Many changes of one kind are one line. What went furthest up and furthest down among them has a line of its own: 100 that became 105 says nothing of 200 that
became 999,999, and neither does 0 that became 5. What nobody can compare, such as a binary file outside the pictures folder, is named.

**Each run is kept for 90 days:** when, which versions, seconds, tokens, what each way said and every line that was different. `harness ways last`
shows them, and `harness ways last --json` gives them to a program: file, place, old, new, how often, what was said (`is`) and why. Of one way 40
are kept, first those that nobody had asked for, and `left_out` counts the others. A run from before 29 December 2026 has only its sentences, and
says so. A line that only one machine had, while the way counts as the same, isn't among them: the note below the way has the shortest one.

## When something can't be read: the way `unread`

`ways/unread.py` asks each everyday answer of the harness once more while something that it reads is broken. Each of its files is closed once. Once all
of them have entries that lack something. And once all of it is as a newer version leaves it, with one more column, with words that nobody here
knows yet, and with another machine that says something new. It finds the files by itself, so a new store needs no line there. A new command or a new
hook does, in the lists at its end.

Each line says what becomes of an answer then: it `breaks itself`, `loses all` or `loses something`, and that `without a word` if nothing in it says so.
Some 90 lines stand there every time. Nearly all are closed files, which hardly ever happens, and nobody repairs those for their own sake. What
counts is a line that wasn't there before or that ends in another way. And no line with `from a newer version` may stay, because that happens at
every release, for as long as two versions run side by side.
