# Where in this program does it belong?

A wish names no file. `harness where` says which places of a program it is about, before anybody has read the project.

```sh
harness where "a bill that was paid twice"   # the places that fit, the likeliest first
harness where --show app/bills.py:pay        # one place whole, with everything that uses it
harness where --show :pay                    # the same, without knowing the file
harness where --parts                        # what the program consists of, what changed this week, who works where
```

Each takes `--repo FOLDER` for another checkout and `--json`. In a folder with several repositories one answer covers them all.

## What you read

At most 9,000 letters, which is less than 3,500 tokens. Up to 20 places, grouped by file. The number says how likely each is. The first three come
with their code, and all with who uses them and what they use. Below stand up to eight further files, the commit that was read,
and how many files of your own were read on top of it.

- **It's a beginning, not a list of everything.** See [how good it is](#how-good-it-is).
- **"Uses" and "used by" show only what is sure,** four each. `--show` has up to 60.
- **It says what it hasn't read:** files in other languages, and program files above 2 MB, which no person writes. If most of a
  program is in another language, that stands first.
- **If it can't answer,** it says why in one sentence: no Git here, a repository that Git can't read, no commit yet, nothing in a language that
  is read, no such word, more than 12 repositories in one folder, or more than 3,000 open files that are in no commit.

## One map for all, and your own changes on top

There is one map for each program and commit on a machine. It lies in the harness's cache folder, outside every checkout, so
nothing of it is in Git, nobody edits it, and two agents can't clash over it.

- **Nobody draws it on purpose.** Whoever asks first after a new commit has it made, in a process of its own. It goes on from the map
  before, so only the changed files are read. There is no service and no timer.
- **Nobody waits for it but the very first.** As long as a new one is being made, the one before answers.
- **It's never old.** What your checkout has otherwise than the map, open files too, is read when you ask.
- **Nobody reads half of one.** It gets its name only when it is whole. If its maker is ended, the next who asks begins anew.
- **The two that were used last stay.** The maps of a repository that is gone go too.

A checkout that differs from the main line in more than 150 files gets the map of the commit where it left the line, or of its own
commit.

On a machine with little else to do:

| | Files | First map | A question | Map |
| --- | --- | --- | --- | --- |
| This program | 400 | 4 s | 0.6 s | 13 MB |
| A server with its screens elsewhere | 1,500 | 15 s | 0.9 s | 56 MB |
| The largest one that was tried | 33,000 | 60 s | 3.5 s | 196 MB |

Twenty agents in twenty worktrees, each with changes of its own, asked in the same second when there was no map. Each got its own answer
after 4 seconds here and 15 in the server, and the map was made once.

## For a program

```python
where.places(root, wish)
where.parts(root)
where.working(root)
```

- **`places`** gives the answer as text, for an order or a packet. It's empty if there is none. It never fails, and waits at most 5 seconds for a map.
- **`parts`** gives the picture as data: each part with its name, sentence, files and week, and how much each uses the others.
- **`working`** says who is at work now, and in which parts. It is the list of `harness radar threads`.

The first question about a new program can come back empty after those five seconds. The map is then made all the same, and is there
the next time.

## The parts of a program

A program groups the files by who uses whom, into 9 to 16 parts. A small model gives each one a name and a sentence, once. It
gets the names of files and the first words of their first comment, never code. If it doesn't answer, a part is called after its folder until
the next commit.

**Whoever knows the picture finds it again.** The parts of a new commit begin from those before. A file stays where it is, unless it
clearly belongs elsewhere now. A part keeps its number, and gets a new name only if more than a third of its files are others.
Over 600 commits of this program at most four files changed their part in 30 commits. Everything is grouped anew only if
that would be clearly better.

Names and numbers lie in the harness's state folder, for each machine by itself. So for a page that everybody sees, one
machine has to deliver them.

## How good it is

Measured on changes that were really made: the sentence of the commit was the wish, and the code was the one before it. Counted is how much of
what was then changed the answer names. No model is asked.

| Changes | Files | Places |
| --- | --- | --- |
| 12 that were kept apart until the end | 78 % | 41 % |
| 12 of four programs that were never used for tuning | 77 % | 62 % |
| 152 of the same four programs | 79 % | 64 % |
| The search of the first trial on those 152, its first 14 places | 58 % | 31 % |
| This one there, only what stands in the list by itself | 72 % | 54 % |

Twelve changes are few: twelve drawn by lot from the 152 name anything from 42 to 83 % of the places. All 152 together are good to 6 points.
It was lowest in the server, 42 %.

**What decides the order:** how well the words fit the text, the name and the path, how many of the telling words are there, whether earlier
commits with like words changed the file, whether it was changed just now, what the places around it say, and how long it is.
The weights were fitted on 300 changes of six programs, and each program was judged by weights that hadn't seen it. "Changed just now" is
the strongest sign.

**The links** were compared with Python's own parser, in this program and in the server. 93 and 97 % of the shown ones are right, and 98 and 99 % of
those that are there are found. The first version went by the name alone. Then 65 % were right.

### What comes from whom

- [Sourcegraph](https://sourcegraph.com/blog/keeping-it-boring-and-relevant-with-bm25f): name, path and text are weighed together in one sum. SQLite can do that by itself.
- [aider](https://github.com/Aider-AI/aider/blob/main/aider/repomap.py): the weight goes on from what fits to what it uses and who uses it. A rare name says more
  than one that many have, and a name said letter by letter says most.
- [A study of old commits](https://arxiv.org/abs/2502.07067): what earlier commits with like words have changed. In our trials it helped much less than there.
- [ivar](https://dev.to/mnzs/a-code-graph-for-agents-that-spans-repos-and-parallel-features-dme) and the users of CodeGraph: one map for all, and each one's changes on top.
- **Not taken:** [Cursor's search by meaning](https://cursor.com/blog/semsearch) needs a model of its own and a service. CodeGraph and Graphify answer who calls
  a function, but a wish names none ([compared](plan.md#10-a-map-of-the-code-that-draws-itself)).

## Another language

It reads Python, TypeScript and JavaScript, all through `reach.py`. Nothing on our machines reads the others for us: there is no
ctags and no tree-sitter. A trial of 27 lines, without a new package, found 87 % of the functions in a program of 5,100 Rust files, and
did Dart as well. So this is the price:

- **Once, for all languages with braces** (Go, Rust, Java, Kotlin, Swift, C#, Dart, PHP, C): one shared reader of 40 to 60 lines in `reach.py`.
- **For each of them** about five lines, which say what the head of a function looks like and how comments and quotes are written, and
  a comparison with a real program.
- **Ruby, Elixir and others without braces** need a reader of their own, about as long as the shared one.

None is built yet. The first project that needs one brings it.

## Whoever changes it

- `where_map.FORM` goes up with every change of the tables or of what goes into them. Old maps are then left alone.
- A map that went on for long is made anew now and then: SQLite weighs words by all places there ever were (`where_map.worn`).
- The weights are fitted, not chosen. Whoever changes a sign measures again, on programs that the weights have not seen.
