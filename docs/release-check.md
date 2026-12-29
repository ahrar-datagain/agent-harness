# Check a release before pushing

Run `uv run harness release check` inside the repository. It compares the committed
`HEAD` with the last fetched `origin/main`. Check the fetch age in the report.
If main moved, merge or rebase first. To check a particular pair, use
`--base` with the full approved commit and `--candidate` with the proposed commit.

Read the checker version on the first line. If the candidate checked itself,
repeat with the command from the approved version for an independent result.

**If the candidate takes out a part that the approved version's check loads,** that
one ends with `release_worker_failed` and names the part. For versions from before
27 December 2026 it is `harness_core.decisions`. Then do both: start the approved
version's check with `--source`, which loads nothing of the candidate and is
independent, and the complete one from a checkout of the candidate, with
`uv run harness release check --base BASE --candidate COMMIT`. From the next version
on, the approved one can do it alone again.

The check compares each author's and committer's name and email together,
exactly as Git stored them. A pair anywhere in the approved history already
counts as public in either role. Local Git settings have no say. For each new
pair the report gives one `git show` command for its first commit. Run that
command locally to see the name and email. The report keeps both private.

If you approve all the changes, including every new pair, prefix the printed
command with `uv run` and rerun it with `--accept`. The digest covers both
commits and the exact new pairs. Approval cannot clear a leak. A private name in a commit
message or file still holds the release even if you approved it as an author.
If Git recorded a personal address, set your Git email to a GitHub noreply
address and rewrite the unpublished commits before checking again.

The check scans outgoing history, the exported files and all built wheels.
It verifies the skills, and that the wheels start by themselves in a temporary installation.
It also publishes the export's skills into its temporary folder, the way an
installation will, and prints their digest as `Skills bundle`.
The check works offline using the locked dependencies. If the cache is missing
a package, run `uv sync --frozen` with network access in a trusted checkout
of that version, then rerun the check. A failed build or worker can include
a diagnostic line if it passes the privacy check.

Use `uv run harness release check --json` for every finding, timing and version binding. A missing local list leaves private names
unchecked. Built-in checks still run.

One line names the commands that nobody has called in two weeks, on whichever of our machines, and how many machines
don't count yet. Every call counts, but not `--help` or `--dry-run`. It holds nothing up. Before you take one out, ask
what it is for: its day may not have come.

Exit 3 means fix the listed holds. Exit 1 means the check could not finish.
Exit 0 means the checks passed or the commits were identical and there was
nothing to release. The command never pushes.

The rest of the way out, from the full set of checks to all machines and back, is one command: [`harness live go`](live.md#the-harness-itself). This check is a
part of it.

The check runs on our own machines: lock, format, lint, types, skills, and whether the program still answers like its [models](promises.md), beside the
[main ways](ways.md) on the old and the new version.
[The workflow](../.github/workflows/ci.yml) lists the same. GitHub starts none of this by itself. The workflow is only there to be
started by hand, and that uses paid minutes, so ask the owner first.

A run that stopped early is no result. Only a commit that is green as a whole is published and installed.

## No tests to keep

The owner has said it many times since 25 December 2026: a proof is thrown away once it has proved something, and what stays is the real
work from beginning to end. Until 27 December this repository had 1,311 test functions in 69 files, because "at most 100 files" had been
taken for the order. In 29 versions they had stopped two, both for no reason: a test file with 36 lines too many, and a machine that was
slow.

- **What stays is in `ways/`:** what an agent, a lead and the owner do every day, gone on the old and the new version beside each other.
  Whoever adds something that people use adds it to a way. No way says what is right. It shows what is different.
- **While you build,** prove what you like in any way you like, such as a program that plays random days against your rules. It goes
  before you hand in.
- **What only happens on a rare day,** the [reader](readings.md) of another provider looks for.
- The tests from before are in the tags `all-tests-2026-12-27` and `all-tests-2026-12-25`.

The structure of the T3 tables that a way needs is in `ways/t3_tables.sql`, without a single row. After a T3 that builds them in another
way, write it anew from that T3.

## How a release carries skills

The release builder checks the files in the clean export against the manifest
and packs the skills with the wheels. The digest printed as `Skills bundle`
by the release check names the bundle under `skill-releases` in the harness
data folder. A record under `skill-revisions` says which digest each commit
ships. Two releases with the same manifest share one bundle.

Each machine takes both the bundle and the record before switching to the new
runtime. It keeps the previous bundles so existing links and a rollback still
work. The files and folders in a bundle are read-only because several agents
can link to them. If an older bundle still allows writes, installation removes
that permission before linking to it. If that fails, installation stops
(`skill_bundle_writable`).

## Skills on a machine with an installed release

The machine decides where skills come from. When `~/.local/bin/harness` leads
into the harness runtime folder, every agent's skills come from the installed
release's bundle. A checkout is never a source there, and no flag or setting
changes that. On any other machine the checkout is the source, as before.

The machine stays one with an installed release while an upgrade replaces the
files, while the release record cannot be read and while something on the way
to the runtime is a link. A launcher link left behind after the runtime folder
was removed counts too. Doctor then shows `[you] The record of the installed
release cannot be read.` with the reason, nothing is placed and the three
commands below exit 3. Install the release again, or delete
`~/.local/bin/harness` to make the machine one without a release. It is also
one without where the launcher leads elsewhere.

`harness doctor` shows one row per placement and exits 3 while any of them is
`[fix]` or `[you]`.

| Row | What it means | What to do |
| --- | --- | --- |
| `[ok] … comes from the installed release.` | A link into the bundle, or a copy with the bundle's exact files. | Nothing. |
| `[fix] … is missing.` or `… is in need of repair.` | Nothing is placed, a link leads to an earlier or absent bundle, or a copy changed. | `harness doctor --fix` |
| `[you] … It links into a checkout` or `… It is a copy made from a checkout` | The skill came from a checkout. Edits there reach a linked skill immediately. | To use the release instead, move your link or folder outside the agent's skills folder and run `harness doctor --fix`. |
| `[you] … A link stands there that no record proves is the harness's own.` The same with a folder. | Somebody put it there by hand, or replaced what the harness had placed. | Leave it there to keep using it. To use the release instead, move your link or folder outside the agent's skills folder and run `harness doctor --fix`. |
| `[fix] … An installation from the release was interrupted here, and its place holds something else now.` | A repair stopped half-way, and somebody replaced what it had placed. | `harness doctor --fix`. It ends the installation, leaves what is there and names the next step. |
| `[you] … An installation was interrupted. Its place is …` | An installation stopped half-way where no repair comes by itself: the next release dropped the skill, or somebody had named the folder with `--home`. | If the release still ships the skill, repeat installation for that folder. Otherwise leave the files in place and report the interruption. |
| `[you] … An installation was interrupted here, and its record does not fit what is there.` | The record was changed by hand. | Delete the record file that the row names and run `harness doctor`. What was kept stays on the list. |
| `[you] … The system refused a step here.` | No space, or a folder that does not let its owner write: the agent's, or the harness's own for this placement. | Check the folders the row names, then run the same command again. The other placements were served all the same. Delete nothing. |
| `[you] … Its folder has no write permission, and the system moves no such folder.` | A folder made read-only, or a copy made by hand from a bundle. The harness changes nobody's permissions. | Give that folder write permission yourself, then run the same command again. |
| `[you] … This agent's skills folder could not be read, so nothing is written there.` | A failed read, or a link to a volume that is not there. A repair writes only where it has read. | Bring the folder back or make it readable, then `harness doctor --fix`. |
| `[you] … This volume cannot exchange folders and links safely.` | The agent's skills folder is on a volume that lacks the one step every change here is made of. | Put the whole folder aside, make an empty one on another volume and link to it from the old place. Copy only your own skills into it, then run `harness doctor --fix`. Do not move the folder itself: a record belongs to one place, so everything in it would become nobody's. |
| `[you] … This run could not prove that the volume tells a new folder from an old one.` | Mostly other programs that made files there at the same moment. Each run asks the volume again. | Run the same command again. Only if it says so every time, do what the row above says. |
| `[you] … is no longer part of the installed release.` | The release dropped the skill. A link to it goes with the next `harness skills install`, and so does a copy that is byte for byte what our release had: the copy is [kept](#what-is-kept). A copy that somebody has changed stays, and agents go on reading it. | If agents no longer need that one, move it out of the agent's skills folder. A later release that ships it again takes it up again. |
| `[you] Something is kept in …`, `… is damaged` or `… could not be looked at` | Not about a placement but about what is kept. They come also where no agent is set up. | [As below](#what-is-kept). |
| `[you] The installed release … carries no skill bundle.` | The only skills row. No placement is checked against a checkout instead. The row reads differently when the bundle fails its check or the release record cannot be read. | Install a release that carries its skills, or follow the row. |

`harness skills install`, `harness onboard` and `harness doctor --fix` do the
same three things with placements. They create a missing placement from the
bundle. They repair a placement that already comes from a release. They leave
every other placement exactly as it is and print its row. Without a usable
bundle all three place nothing and exit 3. `harness skills install` refuses
`--release-root` there (`skill_release_only`).

What a release placed is told by its record and by nothing else. A link that
leads into the harness data folder and has no record is somebody's own, and all
three leave it alone. One made by hand in the place of a release's link, with
exactly the same text, can look the same to the record. The next release then
replaces it like the one that was there, and keeps it.

Records for release placements are kept in `skills-release` in the harness
state folder, beside `skills`, which holds the records of placements made from
a checkout. An older harness build reads only `skills`, so it treats a release
placement as not its own and leaves it alone. It can still add a checkout link
where nothing is placed. Doctor then shows that link as a `[you]` row.

One installation writes at a time. Another waits five seconds for the lock,
then stops without writing if the first still holds it (`state_lock_busy`).
Each checks the installed revision after it gets the lock. Commands that only
read never wait.

### What is kept

When the installed release replaces a skill, the previous folder or link
stays intact. An editor that has the folder open can keep writing to it.
For a replaced folder the installation prints its new location, and
`doctor --fix --json` includes it in `changes`.

On a machine without an installed release, the harness still deletes a link into
a checkout when it replaces or removes it.

The place is `backups` beside the placement's record in the harness state
folder. If the agent's skills folder is on another volume than the state
folder, it is a folder named `.harness-…` beside that skills folder. The
harness refuses if an agent would read skills there (`skill_stage_exposed`), or
if its own state or data folder and any agent's skills folder lie one in the
other (`skill_state_exposed`). That holds for every agent it knows, also for one
that the command is not for. So a command that writes stops while one agent's
folder cannot be told, as with a relative `CLAUDE_CONFIG_DIR`.

`kept` beside `backups` is the list: one small file for each object, with where
it stood, where it lies, when and why. The file is written before the exchange,
so an interruption never loses the place. The list grows by one entry for each
placement that a new release replaces. An entry is taken back only if its
exchange was never made.

To put one back, look at both places first and move what stands there now
aside, to where no agent reads skills. Then move the kept one to where it stood.

`harness doctor` checks the list against the files.

| Line | What it is | What to do |
| --- | --- | --- |
| `An installation was interrupted. Its place is …` (`skill_pending`) | An installation that stopped half-way, whatever folder it was for. What had stood there can lie in the place the line names. | Follow the advice in the row before putting anything back. |
| `Something is kept in … that nobody had meant to put there` (`skill_kept_unresolved`) | Another program put something under the skill's name in the moment before an exchange, or no entry of the list fits what lies there. A version from before the list kept folders there too. | Look at it and take what you need. The harness neither puts it back nor deletes it. Delete it by hand when nobody needs it, and the line goes. |
| `An entry in the list of kept objects is damaged` (`skill_kept_invalid`) | One file of the list that cannot be read, or that names another placement or a place where nothing is kept. | If its permissions are not 0600, set them to that and look again. Otherwise delete that file. What it named stays, and has the line above from then on. |
| `What is kept in … could not be looked at` (`skill_kept_unread`) | A folder without permission or of another user. | Correct that and look again. |

You may delete by hand anything in `backups` or in a `.harness-…` folder that no
line calls interrupted, and its entry in `kept` with it or not: an entry whose
object is gone does no harm. Do not delete the placement's folder of records
itself.

### When the next release is installed

One digest names the whole bundle, so after an installation every link leads to
the earlier bundle and doctor marks it `[fix]`. `harness skills install` then
exchanges each link for one into the new bundle. It belongs to the installation,
as its last step, once the release record is written:

```sh
"$HOME/.local/bin/harness" skills install
```

Of the skills it touches only their placements, and says how many it placed, how many were there already and how many it left.
Then it puts [everything else that belongs to the harness](#refresh-installed-hooks) in place.
Exit 3 means that it left something that is somebody's own, or comes from a
checkout. The rest is done all the same. `harness doctor --fix` does it too.

The exchange is one step: at every moment the name leads to a complete, verified
skill, either the earlier one or the new one. The earlier bundle stays on disk.

A session that reads a skill during the exchange gets one of the two. For a
skill the release did not change, both hold the same bytes, so the session
cannot tell and nothing differs. For a changed skill, a running session keeps
what it has already read and gets the new text for any file it opens
afterwards. A new session reads only the new text. A copy is replaced only when
its files differ from the new bundle, in one exchange of folders, and the
replaced folder is [kept](#what-is-kept). An unchanged copy is left in place.

Each placement follows by its own record, whatever release the records beside
it name. A folder can hold placements of several earlier releases: after a
repair that was stopped, for a skill that one release dropped and a later one
ships again, or where a folder was moved in two parts. One `harness doctor
--fix` brings them all to the installed release. A placement that was
interrupted is ended first, by what stands there now. If its exchange was made,
its record is settled. If not, the record says again what it said before, and
what had been prepared is kept and listed. No repair makes an exchange that an
earlier command had begun. It decides afresh.

## Refresh installed hooks

After installing verified wheels in their durable environment and switching the stable launcher, run this as the owner of the
provider settings, before anybody works on the new build:

```sh
"$HOME/.local/bin/harness" skills install
```

**It ends with everything on that belongs to the harness.** Nobody has to switch anything on, and no setting asks whether:

| What | Where |
| --- | --- |
| [The listener](listener.md) that answers all hooks, and its entries | the machine, and each agent that is set up here |
| The hook [after a card](waiting-messages.md#the-hooks) | each agent that is set up here |
| `autoCompactWindow` if it isn't there | Claude Code |
| [The disk](disk.md): a reading and the leftovers every hour, and a look every night | Linux |
| [The daily text](history.md) | Linux |
| [The copy of unfinished work](copies.md), every night after the daily text | Linux |
| [Commits to one place](commits.md) | Linux, if the settings name that place or a copy |
| [Local run history for roster advice](roster-runs.md) | where T3 is |
| [Git keeps what it fetches](git-packs.md) | everywhere, unless somebody has set `false` |
| [TypeScript 7](reach.md#who-uses-what-was-changed), which finds who uses something in the screens | everywhere, 30 MB in the harness's own folder |
| A note with [its version](#which-version-is-where) for the other accounts of the machine | everywhere |

What is there already is not touched. An entry that is to the letter ours counts as ours, also in settings that somebody has
copied from another machine. An entry that somebody has changed stays, and is named. If a person has switched off all hooks of an
agent, they stay off, and the installation says so. A second Codex account with a folder of its own gets none by itself:
`harness doctor` names it.

**The last line says whether all of it is on.** Otherwise each part that is missing has a line `Not on:` with the reason, the
command ends with 3, and the lead of the project `agent-harness` finds it on [their desk](desk.md) until it is on. It is tried again every
night. If an installation ends before it comes to this, the next start of a session on that machine does it.

In Codex new entries come behind all others, because Codex asks a person again about an entry that has another place. Only a
program that puts itself at the end of several lists each time stays behind ours. Before the last line the installation asks
Codex and says which entries still wait for a person under `/hooks`. On the desk that stands only once for each machine, in the line of the
hourly look.

Then `"$HOME/.local/bin/harness" doctor` names only what a person alone can do: sign in, and approve entries in Codex.
`harness doctor --fix` registers the same families again, by their ownership receipts. A changed or unowned entry requires
inspection.

**What a person has approved in Codex no repair rewrites.** Codex runs an entry
only after somebody has approved it, and asks again once a word in it has
changed. So where an entry differs from what the new version would write, doctor
names it, says how it differs and which command changes it. The [entries that ask the
listener](listener.md#where-a-hook-has-to-be-a-program) never differ, so they are approved once.

**An entry that stands in the file does not run yet.** So doctor asks Codex once what is
approved. It asks in a folder of its own, with a copy of `hooks.json` and of what a person
has decided about its entries: Codex's own folder, the sign-in and the network are left
alone. Where an entry does not run, doctor says what Codex doesn't hear without it, for
example what the owner says.

| Doctor finds | It begins with | It counts |
| --- | --- | --- |
| Not approved, older than the installed version, or all hooks switched off | `[you] (waits for a person)` | no: no agent can change it |
| One entry that a person has switched off | `[ok]` | no: it stays off |
| Codex gives no answer, or one that doctor doesn't know | `[unknown] (optional)` | no |
| Missing, cut off, starts nothing any more, or Codex can't read its file | `[you]` | yes: it ends with 3 |

If somebody takes out an entry of their own before ours, ours moves. The commands above
follow it, so nothing has to be taken out first.

`harness listener` says whether it answers and what a step costs. Running sessions of Claude
follow changed settings by themselves, those of Codex from their next session on.

Keep the temporary build and test installation separate from this step.
When doctor reports skill links into a checkout, saved changes to those skills
can reach running agents immediately. Hook repair leaves those placements
alone. `harness doctor --fix` also creates and repairs release placements, as
[the section above](#skills-on-a-machine-with-an-installed-release) describes.

## Which version is where

`harness machines --details` ends with each machine and each account that is known to have the harness: its version, since when, and why
the next one was refused. For one that sleeps it is what was known last, and when it was heard. On 26 December 2026 a laptop had
refused each version for five hours, a second account on a server had got none since the day before, and both were found by chance.

**Whoever stays behind is one line on the desk of whoever leads the harness,** once, until it has caught up:

- **Behind is who could have had a newer version for 30 minutes.** That counts from when the version came onto `main` where the
  [commits of all](commits.md) are kept. With several versions an hour nobody is behind only because the next one is out already.
- **A version counts once that machine itself has it, or half of all that are awake.** So one that was taken back makes nobody late.
- **Who sleeps isn't behind.** After waking there are 30 minutes as well. A line that is there already stays.
- **A second account on a machine needs no list.** Every installation leaves a note in `/var/tmp` that says its version, and the
  account whose threads the others know passes it on. A server that only does runs is asked for its version in the question that
  it [gets once an hour](room.md#allow-a-machine) anyway. One that gets no runs needs a row in `[helpers]` with `any = false` and
  `checkouts = []`. A machine in no settings, and a second account on one that only does runs, can't be found.
- **A version from before 26 December 2026 can't say which it is.** That is said after two looks, an hour apart.

**An installer that refuses a version or breaks off says why,** in a file `NAME.last.json` in the folder `pair-updater` of the
harness's state on that machine. The line has those words:

```json
{"hold": true, "old": "the whole commit that is installed", "rev": "the one that was refused", "reason": "Codex hooks changed"}
```

It counts as long as `old` is what is installed, so nobody has to delete it. Without one the line names the machine from which the
versions go out. The look is once an hour, so a line can take up to 90 minutes.
