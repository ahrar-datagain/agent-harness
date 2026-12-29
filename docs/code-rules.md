# Rules for code

`harness verify-changed` and `harness land-check` run every rule in one pass of [ast-grep](https://ast-grep.github.io/reference/yaml.html)
over the changed files. Only what a change touches is red. A project's old code is left alone.

| Whose | Where |
| --- | --- |
| The harness's, for every project | `packages/harness-core/src/harness_core/rules/*.yml` |
| A project's own | `.harness/rules/*.yml` in its repository |

## A rule

```yaml
id: bare-sleep
language: python
message: A fixed wait hides what it waits for.
note: Wait for the thing itself with `waits.until(check, limit)`.
rule: {pattern: time.sleep($S)}
```

- `message` says what is wrong, and `note` says in one sentence what to do instead. People see both, with file and line.
- Every rule in these folders is red, whatever its `severity` says. A hit counts if one of its lines is new or changed,
  or if a line is gone from its middle or from the end of its block.
- One rule is for one language. For another one write it again below `---`, with the same `id`. TypeScript and TSX are two languages.
- `files` and `ignores` count from the top of the repository.
- An `id` that begins with `part.` is no fault. It tells the harness what a file consists of.
- `.harness-sensors.json` switches a rule off by its `id`.
- A file that ast-grep can't read stops the whole check, and the message names it.

Try one alone: `ast-grep scan --rule FILE PATH`.

**The answer fits on a screen.** Up to five findings of a rule stand one by one, ten in all, and first. A rule with more gets one line: how
many, in which files, the most first, where the first ones are, and what settles it. With `--json` each sentence stands once, under `rules`,
and the findings only say where.

## A rule out of a repair

You have mended a mistake and committed the repair. If a program could have seen it, write the rule into any file and try it:

```sh
harness older rule RULE.yml                                        # on your last commit
harness older rule RULE.yml --repair 1a2b3c4d                      # on a commit, or on the repair of a known fault
harness older rule RULE.yml --looked 14 --wrong src/a.py:12        # you have looked at all 14 hits, and one is no mistake
```

The program takes the version before the repair and the one with it, and refuses a rule that

- has no `note` that says what to do instead,
- is silent on the version before,
- is still red on lines that the repair has changed,
- sees something else than the known fault, in another file,
- makes the check of these files take longer than a second together with all others,
- is wrong at more than one in ten of its hits, those before the repair and those in today's code together.

**Look at each hit and ask on which day it really goes wrong.** The form alone says little. Of the first three rules for the harness one
looked right at 14 of 14 places. At four of them a key forbade the mistake or the result stayed the same, so that rule stayed out. A place is no
mistake either if something around it already sets the limit.

Of two hits on one line the second is called `src/a.py:12#2`.

With `--looked` the rule goes to `.harness/rules/ID.yml`, or into the file there that holds this `id` already, with a line that says on what
it was proven. Commit it with the repair. If it holds for every project, say so in your hand-in: it was only proven in one.

**Some mistakes have no form.** Of 12 waits of a fixed length outside a loop 5 could have waited for the event, and no pattern can tell which. So
the harness has one name for each kind, and `bare-sleep` only lets these two pass: `waits.until(check, limit)`, and `waits.apart(seconds)` for
two readings or a second try. The rule leaves out the files that run without the harness's other modules.

Whoever hands in a repair with a line `Mends: ID` is asked once whether a program could have seen the fault. No answer is fine.

## `arch.travels_without`

Some files also run on another machine, without the rest of their program. What such a file imports has to be with it, or that machine
answers nothing any more. `.harness.toml` names each group, by its files or by the list of names that the program itself sends:

```toml
[travels]
trip = ["src/trip.py:CODE", "src/more.py"]

[travels.stays]
"timer.py: installation" = "only where a service is switched on, and that is at home"
```

- Red is an import that is neither Python's own nor in the group, also one inside a function. Only the changed files are looked at, and the whole
  group if its list has changed.
- `FILE:NAME` is a list of names in that program. It may bring others along (`*MORE`, `*module.MORE`). One that only the running program knows is
  red, and so is a line of the table that names nothing: nobody would see what is missing there.
- A program that has to do without the others is a group of its own, even if it lies beside them there.
- `[travels.stays]` says in a few words why something isn't needed there. For a file of the project that only counts inside a function: at the top
  of a file it breaks everything. A package from outside may stand at the top if it is there in another way.
- The file of the checkout that is being checked counts, so a new name and its reason go out together with the code. Several repositories in one
  folder may share the file above them. The names begin with that of the repository then: `shop/src/trip.py:CODE`.
- A folder without its `__init__.py` is no gap, because Python finds what lies in it all the same. One that is imported itself is.
- It doesn't see what is imported by a text (`import_module(name)`), nor files that aren't Python, such as a list of settings that is read there.

In seven days the harness had this fault three times (25, 27 and 29 December 2026), twice until no command ran on another machine any more.

## `arch.comment`

A comment may stay if a program can see one of these:

1. It has a link.
2. A tool or the law needs it, such as `noqa`, `eslint-disable`, `shellcheck`, `//go:build`, `/** @public */` or a licence. The list is in `comments.py`.
   With a licence, `// Output:` in a Go example or C above `import "C"`, all lines of the comment stay.
   So does the first comment of a shell script, which says how to call it.
3. It is one line of up to 100 characters at the top of the file or right above a definition, where `harness where` reads it for the map.
   For Go, CSS and shell, which the map doesn't have, the same places count.

Everything else that is new or changed is red, and so are the old ones in the innermost function that the change is in. Whoever only takes
comments out there has not changed it, so the others stay as they are. It never judges what a sentence means. `harness verify-changed --fix PATH` deletes what is red, and
leaves a file as it is if its code would not be the same afterwards.

It says how many comments it deleted from how many files, and prints the old ones with file, line and text, because nobody may have read
them. After 30 lines it names the `git diff` that shows the others. In 24 of 60 old ones of the harness stood something that the code can't
say, such as why a value is what it is. Move that first: into a name, into the sentence at the top of the function, or behind a link to the
ticket or page that explains it. In Python that sentence is the docstring, and it may be longer than 100 characters.

More than 200 at once don't go: it changes nothing and says the number. Look at them first. If they are meant, name it:
`harness verify-changed --fix --comments 240 PATH`. The answer has that call ready, with its number. A number that is named has to be
right, also below 200.

**Whoever writes such a comment hears it with one of their next steps,** in every project on Linux, [by the listener](listener.md#new-comments).

Checked are Python, TypeScript, JavaScript, Go, CSS and shell, also shell scripts with no ending or a strange one, by their first line.
Line ends alone are no change. `ast-grep-ignore` silences rules and never hides a comment. A note in JSX beside other code or between two
texts stays red, because people would see another blank without it: take it out by hand.

## The checks in Python, and their marks

Beside these rules stand a few checks that follow the code. The first lines of `sensors.py` name them all, and `harness sensors PATH` shows
what they find in a whole file. Where one is wrong, a mark on that line or the one above it lets the place pass:

| Mark | Lets pass |
| --- | --- |
| `# harness: allow-loop-io WHY` | `arch.n_plus_one_loop`, a query for each row. It looks only at Python. |
| `# harness: allow-raw-thread-equality WHY` | `arch.raw_thread_equality` |
| `# harness: allow-silent-except WHY` | `arch.silent_except` |
| `# harness: allow-tenant-branch WHY` | `arch.hardcoded_customer_branch` |
| `# harness: allow-broad-git WHY` | `arch.broad_git_stage`, in shell scripts |

**A mark that allows nothing is a finding, `arch.idle_mark`,** once a change touches the mark or the line below it: no check would go off there,
or none has that name. Take it out. Old marks elsewhere in the file stay as they are, and so do those of a check that the project has switched off.

If a check of ours goes wrong in a file, `verify-changed` says so in a note, with the place in our code, and still looks at all the others.
