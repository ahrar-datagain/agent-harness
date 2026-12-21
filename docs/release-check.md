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
against `main`. CI runs every check on that exact commit. When the checks
are green, fast-forward `main` to the same commit and delete the branch.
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
to the runtime is a link. Nothing is placed then, and the row says why. It is
not one where no launcher stands or where the launcher leads elsewhere.

`harness doctor` shows one row per placement and exits 3 while any of them is
`[fix]` or `[you]`.

| Row | What it means | What to do |
| --- | --- | --- |
| `[ok] … comes from the installed release.` | A link into the bundle, or a copy with the bundle's exact files. | Nothing. |
| `[fix] … is missing.` or `… is in need of repair.` | Nothing is placed, a link leads to an earlier or absent bundle, or a copy changed. | `harness doctor --fix` |
| `[you] … left as it is. It links into a checkout, so saved edits there reach agents at once.` | The placement was made from a checkout before the release was installed. | `harness skills move` |
| `[you] … It links into a checkout that is gone, so agents cannot load it.` | The same, and the checkout or the skill no longer exists. | `harness skills move` |
| `[you] … It is a copy made from a checkout` that matches or differs from the installed release. | A copy placed from a checkout. | `harness skills move` |
| `[you] … Its move to the installed release stopped half-way.` | A move was interrupted. Nothing else writes to that agent's folder until it is settled. | `harness skills move` finishes or undoes it. |
| `[you] … A link stands there that no record proves is the harness's own.` The same with a folder. | Somebody put it there by hand, or replaced what the harness had placed. The row says how it compares with the installed release. | If it is yours to replace, move it out of the agent's skills folder and run `harness doctor --fix`. |
| `[you] … is no longer part of the installed release.` | The release dropped the skill. Its placement still works and still leads to the earlier bundle. | Nothing removes it yet. `harness skills inventory` shows where it leads. |
| `[you] The installed release … carries no skill bundle.` | The only skills row. No placement is checked against a checkout instead. The row reads differently when the bundle fails its check or the release record cannot be read. | Publish the bundle with the command above, or follow the row. |

`harness skills install`, `harness onboard` and `harness doctor --fix` do the
same three things and nothing else. They create a missing placement from the
bundle. They repair a placement that already comes from a release. They leave
every other placement exactly as it is and print its row. Only
`harness skills move` changes where an existing placement comes from. Without a
usable bundle all three place nothing and exit 3. `harness skills install`
refuses `--release-root` there (`skill_release_only`).

What a release placed is told by its record and by nothing else. A link that
leads into the harness data folder and has no record is somebody's own, and all
three leave it alone.

Records for release placements are kept in `skills-release` in the harness
state folder, beside `skills`, which holds the records of placements made from
a checkout. An older harness build reads only `skills`, so it treats a release
placement as not its own and leaves it alone. It can still add a checkout link
where nothing is placed. Doctor then shows that link as a `[you]` row.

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
replaced folder is kept beside its record. An unchanged copy is left in place.

An agent's folder whose records name two different earlier releases is left as
it is (`skill_generation_conflict`). Inspect it with `harness skills inventory`.

## Refresh installed hooks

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
