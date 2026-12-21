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
When doctor reports skill links into the development checkout, saved changes
to those skills can reach running agents immediately. Hook repair leaves the
skill installation method alone.
