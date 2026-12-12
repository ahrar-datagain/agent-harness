# Check a release before pushing

Run `uv run harness release check` inside the repository. It compares the committed
`HEAD` with the last fetched `origin/main`. Check the fetch age in the report.
If main moved, merge or rebase first. To check a particular pair, use
`--base` with the full approved commit and `--candidate` with the proposed commit.

Read the checker version on the first line. If the candidate checked itself,
repeat with the command from the approved version for an independent result.
Review changed test adapters and each changed case, answer, pin and input.
Only after accepting those changes, prefix the printed command with `uv run` and rerun it with
`--accept`. Its digest applies only to that pair of commits and that set of
changes. It cannot clear a leak or a failing case.

The check scans outgoing history, the exported files and all built wheels.
It verifies the skills and runs the matrix against a temporary installation.
Use `uv run harness release check --json` for every finding, timing and version binding.
A missing local list leaves private names unchecked. Built-in checks still run.
Exit 3 means fix the listed holds. Exit 1 means the check could not finish.
Exit 0 means the checks passed or the commits were identical and there was
nothing to release. The command never pushes.
