# What is left of a clash

Two things can be left after a merge that clashed, and both look like a finished one. The harness names both and changes
nothing by itself.

## Git remembers answers although nobody asked for it

Git can remember how a clash was solved and fill the answer in when it meets the same lines again. That is called `rerere`.
**It also does so where nobody has set it,** as soon as the folder `rr-cache` is in the repository. One command or one
setting that somebody tried once is enough, and all worktrees of a repository share the folder.

```
$ harness radar
shop: Git fills in earlier answers to clashes by itself, and nobody has set that. `git -C /work/shop config rerere.enabled
false` ends it for all its worktrees, and `true` instead of `false` keeps it.
```

`harness radar`, the brief at the start of a session and `harness doctor --workspace PATH` say so until somebody has decided.
Nothing has to be deleted. With `true` the line goes away as well.

**Why it matters:**

- **Git compares only the text between the marks.** It doesn't look at what stood there before, at the name of the file, or
  at anything around the place.
- **It remembers only files that clashed.** If the answer also needed a change in another file, that part is missing.
- **It leaves no marks behind.** The merge still stops, but whoever looks for marks finds none and takes it for finished.

The day it comes from: on 23 December 2026 Git filled in five files by itself, all of them right. A script found no marks and
stopped before its next step, which was to put a migration behind another one. The merge was committed without that step.

If you keep it on, look at `git rerere status` and `git diff` before you commit. `git rerere forget PATH` removes an answer.

## Marks in a file that was committed

A file with `<<<<<<<`, `=======` and `>>>>>>>`, each at the start of a line and in this order, still has an open clash. That is
an error, `arch.conflict_marks`, in files of every kind: code, lists, JSON, SQL and pages.

| Where | What it looks at |
| --- | --- |
| `harness verify`, `harness land check` | The files that you name, as they are in the checkout |
| `harness land BRANCH` | What the branch adds to the line |
| `harness candidate accept`, `preview` | What the unit brings |
| `harness sensors` | The files that you name, also marks that were there before |

All but the last leave out what was there already. One kind of mark alone is no clash: a row of seven `=` also stands under a
heading. While you solve a clash, the notes after each save don't speak of it.

**If such marks belong into a file,** as in test data or on a page about Git, name it in `ignore_globs` of
`.harness-sensors.json`. That switches off all code sensors for this file.

**What it doesn't see:** marks of another length (`conflict-marker-size` in `.gitattributes`), files that Git takes for binary,
and a clash that was solved wrongly. For the last one there are only the tests and a reader.

## Why the harness doesn't remember answers itself

Measured on 25 December 2026 with 1,904 merges of one project in three and a half days:

- **A clash that comes back costs seconds,** because the scripts that put a line together already repeat the answer.
- **They come back because the same branch is merged again,** onto another line. That was so for half of all merges.
- **Equal files are not always the same question.** In 15 of 2,274 cases the same three versions of a file were solved in
  another way the second time. One of the first answers still had marks in it.
