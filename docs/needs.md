# What a part needs of a project

The harness works in every project from the first minute, also in one that it has never seen. Nobody switches anything on, and nobody
hears of something that isn't there: no word about migrations where there are none, none about screens in a program for a terminal.

## In a new project

- **Whoever begins there reads in one line how it is tested, checked and built:** "This project is tested with `go test ./...`,
  checked with `go vet ./...`, built with `go build ./...`." If the project's own `CLAUDE.md`, `AGENTS.md` or `GEMINI.md` says so
  already to this agent, nothing is said twice. If a program is there and nothing says how it is tested, that is said, once.
- **`harness verify-changed` names the same test** as long as it doesn't start it itself. It starts pytest and `node --test`
  ([mapped tests](mapped-verification.md)), and never a script of the project just because it is there.
- **Nothing is left in the repository:** no file, no setting of Git and no branch. A `.harness.toml` is only for what nobody can see by
  itself, and a person or their agent writes it.
- **The main line is what the server calls so.** `main`, `master` and `qa` are known by name, and where none of them is there it is the
  one that Git noted at the clone, such as `dev` or `trunk`.

**Where the commands come from,** in this order: what the project itself calls `test`, `lint` or `build` (`package.json`, `Makefile`,
`justfile`, `Taskfile`), then what its tools are always started with (`go.mod`, `Cargo.toml`, `gradlew`, `manage.py`, pytest and some
twenty more), then the first plain test in what its server runs (GitHub, GitLab, CircleCI, Azure, Bitbucket, Travis). If the top of a
repository only holds parts together, each part says it for itself: three are named, the others counted, and `harness verify-changed` names
the test of the part that was changed, however many there are.

**A line of the server is quoted only if each of its words is one of ours** (`pytest`, `npm run test:unit`, `--frozen`), because what an
agent reads goes to the company of its model, and whether a word gives something away can't be seen in it: a customer, a code or a
password can look like any other. Of every other line only the file is named: "tested as .github/workflows/test.yml says".

## The list

It stands in `NEEDS` of `packages/harness-core/src/harness_core/needs.py`, one line for each part. A part whose project has nothing of
that does nothing, says nothing and costs nothing. Whoever calls such a command by hand hears for what it is.

**What nobody has looked at is never taken for a no.** If Git doesn't answer, a file is too large to read or a folder has too many, the
part works as if the project had what it needs. A limit counts only for what is shown. Else a check would leave out a rule of the project
and be noted as passed.

| Part | What the project has to have | How that is seen |
| --- | --- | --- |
| The numbers of migrations between two steps, `harness migration` | migrations of Alembic | `alembic/versions/*.py`, `migrations/versions/*.py` or `alembic.ini`. Others (Django, Rails, plain SQL) are recognised, and `harness migration` says that they aren't counted here |
| The places that an order is about, `harness where`, `harness reach` | Python, TypeScript or JavaScript | the endings of the files |
| [Who handles each subject](listener.md#what-is-asked-when) | a named project lead with captains | the desk and the repositories of the current workspace, in any language |
| [What the program consists of](where.md#everybody-begins-with-the-picture), for someone who gets no captain list | a program, in any language | the endings of the files. Of one that is in none of these three languages it says in one line that there is no map |
| The form of Python files (ruff) | the project uses ruff | a file for it, or its name in what the project needs and starts. Without that only what can't run is said: a broken sentence, a name that is nowhere |
| pyright, eslint, oxlint in `verify-changed` | the project uses it | the same. One that only this machine has says nothing. pyright also needs a `pyproject.toml` at the top, else it would look at everything there is |
| Checks after each edit | a line for the project | `[listener.checks]` of `host.toml` |
| Somebody else in the same file, the known faults of a file, what gets slow with much data | nothing | they look at the file that was just changed, and at what is written down about it |
| Routes, for the pages that a change touches and calls to an address that is gone | nothing | it reads FastAPI, Starlette, Next.js, Express and Hono, and says so if it finds none |
| Main ways, going live | a line for the project | `[ways]` and `[live]` of `.harness.toml` |
| Whether files that also run on another machine have everything with them | a line for the project | `[travels]` of `.harness.toml` |
| Everything about T3, messages, helpers, the clock, memory and tickets | nothing | they belong to the machine or the conversation, and work in every folder, also without Git |

**A step counts as well.** Whoever writes the first migration of a project, or works on one of another project, hears about migrations
from that step on. What a project has is looked up again after ten minutes.

## A new part

It gets its line in `NEEDS`. Without one the listener doesn't start, and the message names the part. If it needs something that nobody
has asked for yet, `HAS` gets a line: what a person calls it, and the names of files by which it is seen. No part looks for a project's
files itself, and none asks what kind a project is or what it is called.

**To see how it does in projects nobody here knows,** ten public ones were played through in December 2026, each of another kind:
a program in Go, a library in Rust, a site in Next.js, Django with migrations, Rails, Java with Gradle, C with make, a repository with
many packages, one with notebooks and one with nothing but text, and a folder without Git. What was wrong in them had seven causes, and
each was mended once for all. Six small invented
ones stay as a [main way](ways.md) of the harness, `ways/strange.py`, and are played before each release.
