# Our own Colophon goes live by itself

This page is about one installation: the Colophon that has our tickets and our pages. A small script brings its new versions live. It is no
part of the harness, which only [checks that the script and its timer are there](everywhere.md). Without a Colophon of your own you need
none of this.

**`colophon-live` says what is live, what is on its way and how the last ten went.** It is installed on the machine that can reach both
GitHub and the server, and a timer starts it there each minute.

## What happens after a merge

Nobody has to do or say anything. 0.56.5 was live 15 minutes after the script had seen it, on 27 December 2026. The checks take 5 to 6
minutes since then instead of 12, so it should be about 8 minutes now. That is an estimate until the next version has gone out.

1. The machines for checks run what Colophon's own workflows run for a pull request, in eleven parts at once. Meanwhile the server builds
   both images.
2. If the version has new settings of its own (`Caddyfile`, `compose.yaml`, `compose.hosted-db.yaml`), these files are put in place. The old
   ones stay beside them under the name of their version.
3. The database gets its changes. Then the new `serve` and `jobs` start.
4. The command line program goes to npm if npm lacks its number, because the pages that come next describe it.
5. The new `web` starts, and after it whatever else the new settings concern, for example Caddy.
6. The script asks for three pages, searches once, and does both again a minute later.
7. Every ten minutes nucleus looks for a new command line program in the release that passed both checks, installs it from npm
   and changes [the number in `colophon.program`](everywhere.md) for the other machines. If somebody moves the link back by hand,
   it stays there until a release brings a new program.

At the end the lead has one line [on the desk](desk.md). Visitors wait a few seconds while a part starts again. When 0.56.5 went live, none of 1,500
requests failed, and the slowest took seven seconds. New settings can cost the requests of one or two seconds.

| What is merged | What happens |
| --- | --- |
| A second version while one is on its way | It goes as soon as the first is through. Of several, the newest goes |
| Only `ways/`, `docs/`, `.github/`, Markdown or tests | It is done within a minute: no checks, and nothing starts again |
| Something that fails a check | Nothing changes, and the line says which check |
| A version that doesn't work | The version before comes back, with its settings. [Changes of the database stay](#going-back) |
| Something, and somebody brings a version live by hand in the same minutes | Theirs stays, and the line says so |
| A new command line program that npm refuses | The rest goes live all the same. It is said once, and the next version tries again |
| npm is slow, the row lacks its number or installation fails | The release stays live. Nucleus keeps the old program, says why once and tries again in ten minutes |
| Anything while no machine has room for the checks | It waits, and tries again each minute |

## The comparison after release

With the comparison installed in `colophon-live`, a line marked `is live` starts a separate job through `harness handed run`.
The job has one hour to compare the two newest such entries. A machine with `small-db` goes the [main ways](ways.md) on
both versions, with up to ten minutes for pictures of invented data. The rest of the hour leaves room for the queue and for
a second machine to check an unexpected difference. No release waits for the comparison.

An unexpected change, a newly failing way or a missing answer gives the captain one line on the desk.
`harness ways last COMMIT --json` shows the run, including any missing pictures.

## Going back

The programs and the settings go back. **What the version has changed in the database stays, and so does what it has published to npm.**

- **The version before has to go on reading and writing after the migration.** We tried that with a table of its own, which the old program
  doesn't know: it ran on. A new column that must have a value and has no default would already stop it from writing. If the version before
  can't go on, the number of the new one belongs into `stop_first` in Colophon's `scripts/release.sh`, and then it waits for a person.
- **A migration that fails leaves nothing of itself behind,** and the version before runs on. Migrations of the same version that came before it
  stay.
- **npm keeps the command line program** that the version brought. The number can't be used again.

## What waits for a person

It is said once and tried again each minute, so it goes on by itself as soon as the reason is gone.

- **New settings change a database, a `volumes:` entry, or drop a service.** A wrong step there can cost data. Put the new compose file on
  the server yourself, and keep the old one.
- **New settings don't fit the server,** for example because its `.env` lacks a value.
- **Somebody has changed a settings file on the server since the last version,** and this version has a new one, which would undo that. If that
  is right, say `colophon-live go`.
- **The version must not run beside the one before** (`stop_first` in Colophon's `scripts/release.sh`). Bring it live by hand.

**Nobody brings the other files of `deploy/`,** `backup.sh` for example, and nothing says that they have changed. That is rare: it happened to
none that the server uses in the last 30 days.

## By hand

```sh
colophon-live         # what is live, what is on its way, and the last ten
colophon-live back    # the version before again. It stays until something new is on main
colophon-live go      # the newest once more, although it didn't work before, or over a settings file that somebody has changed. If it is
                      # live already, npm is asked once more
```

`journalctl --user -u colophon-live` has all it did, and the folder of the script has the full text of the last checks.
