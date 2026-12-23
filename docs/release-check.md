# Check a release before pushing

Run `uv run harness release check` inside the repository. It compares the committed
`HEAD` with the last fetched `origin/main`. Check the fetch age in the report.
If main moved, merge or rebase first. To check a particular pair, use
`--base` with the full approved commit and `--candidate` with the proposed commit.

Read the checker version on the first line. If the candidate checked itself,
repeat with the command from the approved version for an independent result.
Review changed test adapters and each changed case, answer, pin and input.

The check compares each author's and committer's name and email together,
exactly as Git stored them. A pair anywhere in the approved history already
counts as public in either role. Local Git settings have no say. For each new
pair the report gives one `git show` command for its first commit. Run that
command locally to see the name and email. The report keeps both private.

If you approve all the changes, including every new pair, prefix the printed
command with `uv run` and rerun it with `--accept`. The digest covers both
commits, the case changes and the exact new pairs. Approval cannot clear a
failing case, a mismatched inventory pin or a leak. A private name in a commit
message or file still holds the release even if you approved it as an author.
If Git recorded a personal address, set your Git email to a GitHub noreply
address and rewrite the unpublished commits before checking again.

The check scans outgoing history, the exported files and all built wheels.
It verifies the skills and runs the matrix against a temporary installation.
It also publishes the export's skills into its temporary folder, the way an
installation will, and prints their digest as `Skills bundle`.
The check works offline using the locked dependencies. If the cache is missing
a package, run `uv sync --frozen` with network access in a trusted checkout
of that version, then rerun the check. A failed build or worker can include
a diagnostic line if it passes the privacy check.

If a worker changes either copy of the case catalog, the check stops without
a verdict on the cases. Use `uv run harness release check --json` for every
finding, timing and version binding. A missing local list leaves private names
unchecked. Built-in checks still run.

Exit 3 means fix the listed holds. Exit 1 means the check could not finish.
Exit 0 means the checks passed or the commits were identical and there was
nothing to release. The command never pushes.

Push the checked commit to a temporary branch and open a pull request
against `main`. CI runs every check on that exact commit. Wait until all four
required checks appear and report success on that commit, including
`lock, lint, format, types, tests`, `Mapped Node tests (22)`,
`Mapped Node tests (24)` and `Mapped Node tests (26)`.
For a retry, choose **Re-run all jobs** so every worker gets a plan from
the same attempt as its results.
Then fast-forward `main` to the same commit and delete the branch.
The push to `main` then reuses the pull request's result instead of running
the suite again. Install only that verified commit.

## Publish the release's skills

A release carries its skills as a bundle that agents can read without a
checkout. After installing the verified wheels and before writing the release
record, run the new launcher on the clean tree the wheels were built from.

```sh
"$HOME/.local/bin/harness" skills bundle --release-root CLEAN_TREE --revision COMMIT --pin DIGEST
```

`CLEAN_TREE` is the export of the verified commit and `COMMIT` its full ID.
`DIGEST` is the value the release check printed as `Skills bundle`, or
`skills_bundle.release_id` with `--json`. The command checks every file against
that digest, publishes the bundle in the harness data folder in one step and
records which revision shipped it. The bundle's folder is named by the digest,
so a release that changes no skill reuses the one already there.

A published bundle cannot be written in. All agents that link to it read the
same files, so a save through one agent's folder would change the skill for
every agent. The command takes the write permission from every file and folder
of the bundle. A bundle that an earlier version published is closed the same
way by the first command that places or moves something, before anything links
to it, and that command says so in one line. If the permission cannot be taken,
nothing is placed (`skill_bundle_writable`). A copied skill stays its owner's to
change. Nothing deletes a bundle: a link, a record or an open move of any agent
can still need it. To delete one by hand, run `chmod -R u+w` on its folder first.

Nothing published is ever replaced. Run the command again after an
interruption and it finishes the work. Exit 3 means it refused: the tree holds
something the commit does not, or the digest is not the approved one. Publishing
a bundle changes no agent's skills folder.

To see what each agent's skills folder holds, run `harness skills inventory`.
It lists every placement of a harness skill with its kind, where a link leads,
whether its files match the installed release and the state of its installation
record. It changes nothing and exits 0 whenever the listing completes. Other
entries in a folder are counted and never named. Add
`--release-root CLEAN_TREE --pin DIGEST` to compare with a release before
installing it, and `--json` for a versioned document.

The listing is a census. It lists each agent's folder once and reads every
installation record once, and its last line says how many entries and records
that was. It looks no closer at an entry it does not know, and a comparison
reads past at most 64 ignored leftovers in a working copy's skill, such as a
cache folder or an editor's swap file. Beyond that the skill is shown as not
compared (`skill_tree_leftovers`).

Where a link leads is the system's answer. The listing looks through each link
once and takes what the system finds there, or the reason nothing can be
reached: the target is gone, a step on the way is not a folder
(`skill_target_path`), or there are more links in a row than the system follows
(`skill_target_loop`). A folder is compared only after it was reached a second
time without following any link, from the top of the disk down, and found to be
the very folder the system saw. Everything compared is then read through that
open folder.

It is a link into a release only if it leads into a bundle whose manifest
matches the digest in the bundle's name, and the store's folder of that name is
the folder itself: one that is a link is no release, whatever it leads to
(`skill_bundle_linked`). It is a link into a checkout only if an installation
record for that placement names it, or if it leads into the tree given with
`--release-root`. Every other link is shown as a link elsewhere with its path
and is not opened.

A record names a link by its text, and the harness writes that text as
`<tree>/skills/<name>`. The tree may be reached through links, also where the
tree's own folder is one: the system follows them. Below it, `skills` and the
skill's folder have to be the folders themselves. If one has since become a
link, the row says so and nothing there is opened, also where that link leads
into a release. A recorded link whose text is not in that form, or goes back up
with `..` after `skills`, and that leads to nothing the harness knows, is shown
as a link elsewhere (`skill_target_form`). An older record made with the
`--releases-root` option is listed as a link into a checkout and compared that
way.

Each link's row has the place its text names and, where that differs, the
place the system finds. A row that does not match also shows the text exactly
as the link holds it where that says more, and `--json` has it for every link
as `link_text`.

What is shown of a text follows how the system reads it: through each link
on the way. A name is shown only if the system looked it up inside a folder
the listing shows. Past a link that leads out of those folders the names are
names of folders shown nowhere else, so that text reads `<path:redacted>`, and
so does the place it names wherever that would show such a name. Nothing of a
text is shown if the place the system finds is outside those folders or, where
it finds nothing, the last folder it did find is. The place the system finds
is still shown where it is inside one. The name of a folder the listing shows
stands for the names that spell it, so a text that comes into the home by
another way, or passes a linked folder above the harness data folder, is shown
as any other.

The same holds for each agent's folder, the folder of installation records
and the harness data folder. Where each is, is worked out once, and nothing
there is read unless the walk that follows no link reaches the folder the
system finds at that path.

For a link the record reads `record matches but cannot prove it is the same
link` (`equal_unproven` in the document). A link's record holds its text, its
owner and its inode number, and a link made later by hand can have all three.
`record current` is said only where the record holds an identity that no other
object can have, which today is a copied folder on Linux.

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
| `[you] … left as it is. It links into a checkout, so saved edits there reach agents at once.` | The placement was made from a checkout before the release was installed. | `harness skills move --accept-links --home PROVIDER=DIR` |
| `[you] … It links into a checkout that is gone, so agents cannot load it.` | The same, and the checkout or the skill no longer exists. | `harness skills move --accept-links --home PROVIDER=DIR` |
| `[you] … It is a copy made from a checkout` that matches or differs from the installed release. | A copy placed from a checkout. | `harness skills move --home PROVIDER=DIR` |
| `[you] N skill placements are in a move that is not closed, the oldest since …` | The row above the placements it counts. The time is that of the oldest placement's release record. | Close or undo them, as the rows below say. |
| `[you] … moved to the installed release and not closed yet.` | The placement comes from the release and what it replaced is still kept. | `harness skills move --close --home PROVIDER=DIR`, or the same with `--undo` to go back. |
| `[you] … Its move to the installed release stopped before the exchange.` | A move was interrupted before it changed the placement. | `harness skills move --home PROVIDER=DIR` goes on, the same with `--undo` goes back. |
| `[you] … Closing its move stopped half-way.` or `… Taking its move back stopped half-way.` | The last part of a close or an undo was interrupted. | Run the same command again. |
| `[you] … Another placement in this agent's folder is in a move that is not closed.` | Nothing else writes to an agent's folder while a move there is not closed. | Close or undo that move first. |
| `[you] … A link stands there that no record proves is the harness's own.` The same with a folder. | Somebody put it there by hand, or replaced what the harness had placed. The row says how it compares with the installed release. | The row gives the command: `harness skills move --take --home PROVIDER=DIR --skill NAME`, first with `--dry-run`. |
| `[fix] … An installation from the release was interrupted here, and its place holds something else now.` | A repair stopped half-way, and somebody replaced what it had placed. | `harness doctor --fix`. It ends the installation, leaves what is there and names the next step. |
| `[you] … An installation was interrupted here, and what it kept in private was changed since.` | The same, and the harness cannot tell any more what it had kept. | Delete the record file that the row names and run `harness doctor`. |
| `[you] … The system refused a step here.` | No space, or an agent's skills folder that does not let its owner write. | Check the folders the row names, then `harness doctor --fix`. The other placements were served all the same. |
| `[you] … Its folder has no write permission, and the system moves no such folder.` | A folder made read-only, or a copy made by hand from a bundle. The harness changes nobody's permissions. | Run the `chmod u+w` command that the row gives, then the same command again. |
| `[you] … This agent's skills folder could not be read, so nothing is written there.` | A failed read, or a link to a volume that is not there. A repair writes only where it has read. | Bring the folder back or make it readable, then `harness doctor --fix`. |
| `[you] … This volume cannot exchange folders and links safely.` | The agent's skills folder is on a volume that lacks the one step every change here is made of. | Put the whole folder aside, make an empty one on another volume and link to it from the old place. Copy only your own skills into it, then run `harness doctor --fix`. Do not move the folder itself: a record belongs to one place, so everything in it would become nobody's. |
| `[you] … is no longer part of the installed release.` | The release dropped the skill. Its placement still works and still leads to the earlier bundle. | If agents no longer need it, move it out of the agent's skills folder. A later release that ships it again takes it up again. |
| `[you] The installed release … carries no skill bundle.` | The only skills row. No placement is checked against a checkout instead. The row reads differently when the bundle fails its check or the release record cannot be read. | Publish the bundle with the command above, or follow the row. |

`harness skills install`, `harness onboard` and `harness doctor --fix` do the
same three things and nothing else. They create a missing placement from the
bundle. They repair a placement that already comes from a release. They leave
every other placement exactly as it is and print its row. Only
`harness skills move` changes where an existing placement comes from. Without a
usable bundle all three place nothing and exit 3. `harness skills install`
refuses `--release-root` there (`skill_release_only`). The low-level
`harness skills repair` and `harness skills check --repair` are refused there
with any options (`skill_repair_managed`): they know nothing of a move.
`harness skills check` still reads.

What a release placed is told by its record and by nothing else. A link that
leads into the harness data folder and has no record is somebody's own, and all
three leave it alone.

Records for release placements are kept in `skills-release` in the harness
state folder, beside `skills`, which holds the records of placements made from
a checkout. An older harness build reads only `skills`, so it treats a release
placement as not its own and leaves it alone. It can still add a checkout link
where nothing is placed. Doctor then shows that link as a `[you]` row.

### Move placements made from a checkout

`harness skills move` changes one thing about a placement: where it comes
from. A link into a checkout becomes a link into the installed release's
bundle. A copy made from a checkout becomes a copy of the bundle. A link stays
a link and a copy stays a copy. The move acts only on what an installation
record names as the harness's own.

A copy's record proves the very folder. A link's record holds the link's text,
its owner and its inode number, and an equal link made later by hand can have
all three. So the move leaves links until you say that they are the harness's
own, with `--accept-links`. Without it each such link has its line and the
command exits 3. The option covers only a link that equals its record. It is
needed once: what `harness doctor --fix` does at the next release needs no
option.

A move that writes must be told where. Name one agent's skills folder with
`--home PROVIDER=DIR`, as below. `--all` takes every discovered agent folder in
one run instead. With neither, the command refuses before it looks at any
agent's folder, changes nothing and exits 3 (`skill_move_unchosen`). The same
holds for `--undo` and `--close`. `--all` and `--home` cannot be given
together. Only a preview with `--dry-run` needs neither, and it lists every
folder.

Preview first. The preview says of each placement whether agents will read the
same files afterwards or other text. Then move one placement in one folder,
look at the agent and go on with the rest of that folder.

```sh
harness skills move --accept-links --dry-run
harness skills move --accept-links --home "claude=$HOME/.claude/skills" --skill session-retro
harness skills move --accept-links --home "claude=$HOME/.claude/skills"
```

Each placement is one exchange. At every moment the name leads to a complete
skill: the one from the checkout or the one from the release. The link or
folder that was there is not deleted. It is kept beside the placement's release
record until you close the move. A copy whose files already equal the release
is exchanged too. So nothing that reads the checkout's record, an older harness
build included, takes the placement for its own while the move is open.

A moved placement is open until you close it. While a placement in an agent's
folder is open, doctor shows it as `[you]` with a count and the time of the
oldest in a row above, and `harness skills install`, `harness onboard` and
`harness doctor --fix` write nothing in that folder. `harness skills inventory`
prints the same count.

```sh
harness skills move --undo --home "claude=$HOME/.claude/skills"
harness skills move --close --home "claude=$HOME/.claude/skills"
```

`--undo` exchanges the kept link or folder back. The object that returns is the
one that was there, so the placement is exactly what it was. It needs no
checkout to do so. `--close` ends the way back. It drops a kept link, leaves a
replaced folder where it is kept and removes the placement's checkout record.
Both need `--home` or `--all` like the move, and take `--skill`. All three can
be run again after any interruption: each continues from where the placement
stands. A placement that something else replaced after its close had begun is
given up by the same `--close`: what is there stays. Both work when the
installed release has no usable bundle.

A close asks nothing about the files in the folder. If somebody wrote in it
while the move was open, the line says which files differ from the installed
release, and the next `harness doctor --fix` replaces that folder and keeps it.

### Folders that are kept

A folder that stood in an agent's skills folder is never deleted, not by a move
or an undo, and not by a repair. An agent or an editor can have it open or
write in it up to the last moment. It is moved whole and stays the same folder,
so whoever has it open goes on in it. The line of the command that moved it
says where: `The folder that stood there is kept in …`. `doctor --fix --json`
has that sentence in `changes`, and `skills move --json` has the place as
`backup`.

The place is `backups` beside the placement's record in the harness state
folder. If the agent's skills folder is on another volume than the state
folder, it is a folder named `.harness-…` beside that skills folder. The
harness refuses if an agent would read skills there (`skill_stage_exposed`), or
if its own state or data folder and any agent's skills folder lie one in the
other (`skill_state_exposed`). That holds for every agent it knows, also for one
that the command is not for. So a command that writes stops while one agent's
folder cannot be told, as with a relative `CLAUDE_CONFIG_DIR`.
Nothing removes a kept folder. Delete it yourself when you no longer need it.

The move leaves these as they are, prints a line for each and exits 3.

| Line | What it is | What to do |
| --- | --- | --- |
| `No installation record proves it is the harness's own.` (`skill_move_unproven`) | A folder or link under a skill's name that the harness did not place, or that was replaced since. | Look and decide with `--take`, as below. The line gives the command. |
| `What stands there is neither a folder nor a link.` (`skill_take_type`) | A file under a skill's name. No agent can load it. | Move it out of the agent's skills folder and run `harness doctor --fix`. |
| `It belongs to another user.` (`skill_take_owner`) | A folder or link of neither yours nor root's. | The same, by its owner. |
| `It equals its record, but a link's record cannot prove it is the same link.` (`skill_move_link`) | A link into a checkout, as the harness made it, or an equal one made since. | Run the move with `--accept-links`. |
| `An installation from the release was interrupted here.` (`skill_pending`) | Nothing of a checkout is left to move. | `harness doctor --fix` finishes it. |
| `Cannot read the installation record` and the file's path | Whose the placement is, or where its move stands, cannot be told. | Delete the named file and run `harness doctor`. It names the next step. |
| `The installed release does not ship this skill.` (`skill_not_shipped`) | A checkout's skill that no installed release carries. | Nothing. It stays until a release ships it. |
| `Its move began with an earlier release.` (`skill_generation_conflict`) | A move stopped before its exchange and a newer release was installed since. | `harness skills move --undo --home PROVIDER=DIR`, then the same without `--undo`. |
| `Something else took its place during its move.` (`skill_move_conflict`) | The placement was replaced or deleted by hand while its move was not closed. | `harness skills move --undo --home PROVIDER=DIR`. If the place is empty, what the move displaced returns to it. If nothing had been displaced yet, the move is given up and what is there stays. |
| `The link that would come back leads to no skill an agent can read` (`skill_undo_unreadable`) | An undo of a link whose checkout, or whose skill in it, is gone. Nothing is changed, and agents go on reading the release. | Put the named file back and run the undo again, or close the move. |
| `Something else stands where the link or folder belongs that its move still keeps.` (`skill_move_blocked`) | The same undo, where returning the kept object would replace somebody's own. | Move what stands there out of the agent's skills folder and run the undo again. |
| `Its move is closed or being closed, so there is no way back.` (`skill_move_closed`) | An undo was asked for after the close began. | `harness skills move --close --home PROVIDER=DIR` finishes it. |

### Give the place of something nobody recorded to the release

Agents and people copy an edited skill into an agent's folder by hand. No
record names such a folder or link, so the move leaves it. `--take` is the word
of a person that the release may have its place. Look first:

```sh
harness skills move --take --home "claude=$HOME/.claude/skills" --skill centaur --dry-run
harness skills move --take --home "claude=$HOME/.claude/skills" --skill centaur
```

Both print what stands there: a folder or a link and where that leads, which
files hold other text, which are only there and which only the release has. A
link that leads somewhere the listing does not know is not opened, and the line
says so.

It is the same single exchange as any move, so an agent finds the skill at
every moment. Do not move the old one aside by hand: the skill would be missing
until something is placed. What stood there is kept whole, `--undo` puts it
back, and `--close` leaves a folder [where it is kept](#folders-that-are-kept)
and prints where. The new placement has the kind the agent needs. After an undo
the old one is somebody's own again, and no later release replaces it.

`--take` needs one `--home` and one `--skill` (`skill_take_unchosen`).
`--accept-links` never takes, and neither does `harness doctor --fix`.

An agent's folder that cannot be read has a line of its own, and so has a
folder given with `--home` that is not there. A folder of installation records
that is reached through a link stops the command before anything is made.

Exit 0 means every chosen placement ended as asked. That is read back from the
folders after the run. Exit 3 means at least one was left as it is, or a folder
could not be read. Exit 1 means a step failed, or another move or repair was
running (`state_lock_busy`). One move or repair runs at a time. Another waits
five seconds for it and then stops without writing. Which release is installed
is read after that wait, so a run that waited never puts an earlier release
back. Commands that only read never wait.

### When the next release is installed

One digest names the whole bundle, so after an installation every link leads to
the earlier bundle and doctor marks it `[fix]`. `harness doctor --fix` then
exchanges each link for one into the new bundle. The exchange is one step: at
every moment the name leads to a complete, verified skill, either the earlier
one or the new one. The earlier bundle stays on disk.

A session that reads a skill during the exchange gets one of the two. For a
skill the release did not change, both hold the same bytes, so the session
cannot tell and nothing differs. For a changed skill, a running session keeps
what it has already read and gets the new text for any file it opens
afterwards. A new session reads only the new text. A copy is replaced only when
its files differ from the new bundle, in one exchange of folders, and the
replaced folder is [kept](#folders-that-are-kept). An unchanged copy is left in place.

Each placement follows by its own record, whatever release the records beside
it name. A folder can hold placements of several earlier releases: after a
repair that was stopped, for a skill that one release dropped and a later one
ships again, or where a folder was moved in two parts. One `harness doctor
--fix` brings them all to the installed release. A placement that was
interrupted is ended first: finished if its exchange was made, taken back if it
was not, and given up where something else stands there now. What stands there
stays.

## Refresh installed hooks

On a machine that [follows model versions](roster.md#the-version-in-use): directly
after the switch, before anybody works on the new build, run
`harness roster upgrade`. It ends with status 0 when all our own runs were read in
and the record of the model versions is in order. If it does not, settle what it
names first. What worked here before that moment counts as the version a line
begins with, and what works later is a trial.

After installing verified wheels in their durable environment and switching the
stable launcher, run these checks as the owner of the provider settings.

```sh
"$HOME/.local/bin/harness" doctor --fix
"$HOME/.local/bin/harness" doctor --json
```

Check the output for each provider where you previously enabled Radar, scale
or compaction. Doctor uses ownership receipts to re-register those families.
An absent family stays off. A changed or unowned entry requires inspection.
Run the matching status command for each opted-in provider, for example
`harness radar hooks status --agent codex`, `harness scale status --agent codex`
or `harness compact status --agent claude`. Confirm that current Codex commands
and their positions are unchanged. Only the provider can confirm trust.
Open a fresh session to load changed settings.

Keep the temporary build and test installation separate from this step.
When doctor reports skill links into a checkout, saved changes to those skills
can reach running agents immediately. Hook repair leaves those placements
alone. `harness doctor --fix` also creates and repairs release placements, as
[the section above](#skills-on-a-machine-with-an-installed-release) describes.
