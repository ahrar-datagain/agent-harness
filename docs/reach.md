# Where else does it have to hold?

A rule is written at the doors that somebody thought of. `harness reach` shows the doors that are most like those, before
anybody else reads your work.

```sh
harness reach                        # everything on this branch since it left the published line
harness reach BASE..TIP              # the commits of one piece. Best where a branch stands on somebody else's work
harness reach BASE..TIP --top 40     # more than the first 20
harness reach BASE..TIP --json
harness reach --users BASE..TIP      # who uses what was changed, for whoever reads it. See below
```

It reads commits and changes nothing. Files that are in no commit yet don't count, and the answer says how many there are. In a
repository with 51,000 places it takes about six seconds.

`harness desk say --ready` shows the first three by itself, from where your branch began.

## What you read

```text
1 commit since 975b167c77: 16 places changed in 7 files, compared with 48,552 others in 1,715 files.
Newly called in several of them, perhaps your rule: with_their_own (5)

You haven't changed these 20, and they are most like what you have changed. Does your rule have to hold there too?
  1. app/routes/payments.py:6121  execute_core
     like auto_issue_one in app/services/issue.py, both have sap_auth_required, required_stale.
```

- **A place** is a function, a method, a class without its methods, or a value at the top of a file. In TypeScript and JavaScript a
  class is one place, and `router.post("/pay", …)` at the top of a file is one too. Two with the same name in a file, such as a
  property and its setter, are one.
- **"They lie on step 3 of 6 of …"** says which [ways through the program](where.md#the-ways-through-a-program) go through your change, with what comes before and after
  it, once they are found. Look at the step after yours: it gets what you have changed. The order for a reader has the same lines.
- **"Perhaps your rule"** is what several changed places call now and didn't call before. Mostly it is something else that the piece
  brought along, see below. A piece can also hold several rules. Go by yours.

**What to do with it:** open each place and ask whether your rule has to hold there. If you leave one out because another piece
will do it, say so to whoever reads your work. A piece that only adds something new, such as a command, has no rule that could be
forgotten elsewhere. Then the list has nothing to say.

**With more than 100 changed places there is no list,** because that is hardly one piece of work, and what is like all of it says
little. Name the commits of one piece. `--top 20` shows the list all the same.

## How good it is

Measured on 12/25/2026 in one large server repository, written in Python, on one week of work. For each of 170 pieces we took the
first repair that followed a reading by somebody else, and gave the command only the commits of the piece before it.

| What the 170 repairs changed | |
| --- | --- |
| At least one place that was there and that the piece had not changed | 84 |
| Only places that the piece had changed itself | 40 |
| No place of a program: tests, words, settings | 46 |

In 76 of the 84 there was something to compare. The weights were chosen on one half of them, and **the other half is what counts**:

| Did the list have a place that the repair changed? | The other half | Both halves |
| --- | --- | --- |
| Among the first 10 | 10 of 38 | 26 of 76 |
| **Among the first 20** | **16 of 38** | 37 of 76 |
| Among the first 30 | 20 of 38 | 46 of 76 |
| The list of another piece, first 20, on average | 0.7 of 38 | 1.4 of 76 |
| Of all places that the repairs changed, among the first 20 | 25 of 172 | 53 of 362 |

So the list finds far more than chance, and **in more than half of the pieces it had none of the places**. It is worth the few
minutes, and never a reason to stop looking. By size, in both halves together, it had one in 17 of 29 pieces with up to 20 changed places, in 16 of 33 with 21
to 100, and in 4 of 14 with more. These numbers are small.

**What didn't hold:**

- **The rule can't be worked out from the names.** The answer named something in 70 of 76 pieces, and in only 14 did the repair bring
  one of these names to a place that lacked it.
- **A place that calls it already is no safer.** 4 of 98 such places had to be repaired, and 46 of 1,302 of the others. So the
  answer doesn't say which ones they are.
- **For TypeScript and JavaScript nothing is measured.** Only the reading of the files is checked, against TypeScript's own parser.

## What it can't see

- **Text of its own:** queries, templates and settings in files that are no program, other repositories, and other languages. It
  reads Python, TypeScript and JavaScript.
- **A place without a rare name in common.** In one piece the forgotten place asked the same question as a changed one in other
  words. It stood at number 379.
- **What two answers tell together,** and what is wrong inside a place that you have changed yourself.
- Tests are left out on purpose, and tables that mostly name tests.
- A name that stands only in texts of the program is compared but not shown, because it can be a password.

## Who uses what was changed

```sh
harness reach --users COMMIT^..COMMIT       # a repair of one commit
harness reach --users BASE..TIP             # several, and without them everything on this branch
harness reach --users BASE..TIP --top 100   # more than the first 20 of each. With --json for a program
```

**Before you read a repair, call this.** The list above looks for relatives, places that are *like* a changed one. This one names who
calls or names the function, the method, the class or the value that was changed. A repair that is right at its own place can be wrong
for somebody who uses it.

```text
1 commit since 975b167c77: 3 things changed in 1 file. Looked for in 2,121 files.

app/desk.py  Desk.close  (no longer there)
  1 place still names it:
    app/office.py:11  leave

app/desk.py:15  Desk.open
  2 places use it:
    app/routes/office.py:40  open_office  (POST /api/v1/office/open)
    app/office.py:8  arrive  (changed as well)
  Not certain, 1 place has the name behind something of which nobody knows what it is:
    app/night.py:15  lock
```

- **"Still names it"** stands first: something is gone, and somebody asks for it. That is broken now. The same goes for a file that has
  another name now, if somebody still imports from the old one.
- **"Use it"** is certain. **"Not certain"** has the name behind an object whose type nobody can tell. Look at those yourself.
  If more than 200 lines have the name behind a dot, they are only counted.
- **Changed as well** means that you read it anyway. The others come first.
- In a class each method and each value counts by itself: if one column was changed, you get who names that column. Of a changed
  `__init__` or `constructor` you get who makes an object of the class.
- An address of the server is named with what it is asked by, also beside each user that is one. The screens lie in another repository,
  so there is one `git grep` that finds who asks the changed addresses. Call it there.
- What nobody looked for is said in a sentence. "Nobody uses these" means that somebody has looked.

**For the screens the harness brings TypeScript 7 along,** which is a language server itself. Each installation fetches that one version
(11 MB, 30 on the disk) into the harness's own folder and refuses it if one bit is another. It is in nobody's path, and a project keeps
its own. If it isn't there, the answer says that nobody looked, and the installation says why it isn't on.

**The finding isn't ours.** Two language servers do it, [ty](https://docs.astral.sh/ty/features/language-server/) for Python and
[TypeScript 7](https://github.com/microsoft/typescript-go). They also say what a file defines and from which line to which. They need the
files and no environment. Ours is only what they don't have: which names the difference has changed, and the answer by places. Tried on
12/26/2026 on five repairs in a server with 2,100 files, where a program with Python's own parser found 545 uses of changed functions,
classes and values:

| | Missed | Wrong |
| --- | --- | --- |
| **ty 1.5.0, as it is built in here** | 0 | 0 |
| ty 1.5.0 alone | 3, all renamed by `import … as` | 0 |
| A search of our own that followed the imports | 0 | 11 |

Of methods and values in classes 55 uses were certain, where our own search had 21. Another 74 lines stood as not certain. By reading them,
about 11 are uses, and the others have the same word for something else. So do look at those.

It takes 6 to 32 seconds on a busy machine. [Pyrefly](https://pyrefly.org/en/docs/IDE-features/) 1.5.3 gave nearly the same on one repair and
took three times as long. Pyright needed more memory than a run gets by default. [SCIP](https://github.com/scip-code/scip) and
[cymbal](https://github.com/1broseidon/cymbal) were only looked up, not tried.

For the screens it was held against a plain search on four changes. Of the lines that the search had more, in files that import the changed
ones, all were words in a sentence. An import from one package of the repository into another is followed too. A test that loads a screen
by its path as a text isn't found.

## For whoever changes the order

Four signs are added: relatives of each changed place, rare names of all changed places together, names in the changed lines, and
who calls a changed place. A place in a changed file counts a little more. The weights and limits in `reach.py` were chosen on the
pieces with an even number. The half with an odd number was looked at several times: for the first version, for two changes that it
judged (one dropped, one kept), and after the reading of files was repaired. So it is not quite unseen any more. Whoever changes a weight measures again, and writes the new figures here.
