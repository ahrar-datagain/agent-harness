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
| `harness land check`, `harness verify` | What is new in the files that you name, as they are in the checkout |
| `harness land BRANCH` | What the branch adds to the line |
| `harness candidate accept`, `preview` | What the unit brings |
| `harness sensors`, and the tests of a landing (`--run-tests`) | All of each file, also marks that were there before |

An old clash that only moved is not new, also when its file has another name now. One kind of mark alone is no clash: a row of
seven `=` also stands under a heading. While you solve a clash, the notes after each save don't speak of it.

**If such marks belong into a file,** as in test data or on a page about Git, name it in `ignore_globs` of
`.harness-sensors.json`, in the repository or in the folder around several. That switches off all code sensors for this file.

**What it doesn't see:**

- marks of another length (`conflict-marker-size` in `.gitattributes`), and marks of which one kind was already deleted
- files that Git takes for binary, also those that `.gitattributes` calls so
- a clash that was open on the line before, if only the text between its marks changed
- a clash that was solved wrongly. For that there are only the tests and a reader

## Is all of a piece really in a release?

Right after joining, `git merge-tree --write-tree --merge-base=START RELEASE PIECE` merges the whole change of the piece
once more. START is the newest published version that PIECE contains. If that prints the same as `git rev-parse
RELEASE^{tree}`, nothing is missing. Otherwise look: something was taken back or lost in a clash, and `git merge-base
--is-ancestor` still says yes. It was quiet at all 76 merges of ours without a clash. Days later it is of no use, because
others change the same lines on purpose.

## Why the harness doesn't remember answers itself

Measured on 25 December 2026 with 1,904 merges in the two repositories of one project, in three and a half days:

- **A clash that comes back costs seconds when the merge is made,** because the scripts that put a line together already repeat
  the answer. What it costs to write such scripts and to read a repeated merge again was not measured.
- **They come back because the same branch is merged again,** onto another line. That was so for half of all merges.
- **Equal files are not always the same question.** In 31 of 2,715 cases the same three versions of a file were solved in
  another way the next time, and one of the first answers still had marks in it. The true share is higher, because many of the
  equal answers were copied by a script. Among commits that were copied one by one it was 19 of 156.
