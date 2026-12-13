# Record a local check and read its result

Use this when you want to tell a teammate which committed files you tested. Recording starts off. A run in your own terminal works the same way as a run by an agent. The result cannot prove who typed the command.

## Approve once

1. Ask a maintainer to [review the project setup](project.md) with `harness project propose` and commit the agreed settings. A private setup can stay outside the repository.
2. In your own terminal, switch to a clean commit you trust. Run `harness check approve`. Confirm that this is the same project before joining an existing history.
3. Review the program, working assumptions, source folders, time budget and end date. For direct pytest, collection runs project code in a new copy. Review the list of tests and any changes before confirming. An answer other than yes leaves recording off for a new checkout.
4. Type `harness check` whenever you want a recorded run. Type `harness status` to see the last recorded result here. Add `--files` to list the tested files. The list comes from the original commit. Private names stay hidden.

Each clone needs its own local permission. Linked working folders can share the same approval, but each has its own results. Another machine needs its own approval. A plain test command leaves no record. If two checks overlap, status follows the one admitted most recently, even if the earlier one finishes last.

### Options for approval

```sh
harness check approve --days 14 --timeout 900 --env EXAMPLE_MODE
```

Approval lasts 90 days by default. In the last seven days, both `harness check` and `harness status` give the end date and show how to renew. After that date, approve again before starting another run. The default time budget is one hour per command. Use positive whole days and seconds. If the date would exceed year 9999, the command shows the largest value it can accept.

Use one `--env NAME` per application setting you need. The names stay in your private configuration. The command reads the values from the launching shell each time. It does not record their values or display child diagnostics when passing them through. A missing setting prevents launch. Restore it and retry. The private home, loader, instrumentation and executable search controls are reserved.

Choose a private command during project setup for a different test program. Enter one direct, offline command during approval. You can quote arguments. There is no shell expansion, pipeline or automatic installation. Never enter a credential in the command. Private mode always reports only the command exit, even for a direct pytest call. For test counts, set the project’s suite to pytest with `harness project propose --suite pytest`, review the shared change and approve it locally.

The executable location is pinned locally. An agent's different search path cannot select a different interpreter. Restore a missing executable or approve its replacement.

For an optional test with a real substitute, use `--optional 3=1` during approval. The numbers refer to the displayed collection. Explain why test 3 may be skipped when test 1 passes. A substitute must actually pass. The exception lasts seven days by default, ending sooner if approval ends. Choose another period with `--optional-days`, up to the end of the approval. An approved skip has a separate line with its end date. Neither a skip nor an expected failure counts as a pass. After the exception ends the case is required again. You can run the suite as usual. Another skip then means incomplete coverage.

A recorded run keeps the judgment it received when it finished. Status tells you if an exception or approval has ended since then.

## Read the result

Here is a two-test example where the test program itself exited successfully.

```text
1 of 2 passed. 1 skipped. Exit 0.
Coverage incomplete. Run the skipped test and check again.
```

The command returns the program's exit status once started. A zero exit alone does not establish a passing suite. The harness counts cases and attempts separately. It checks the original list, discovery, filters, retry settings and the program's actual exit. A missing, filtered, skipped or repeated required case cannot silently pass. A renamed test appears as one removed case and one new case.

New tests run immediately. They are reported separately until a person approves the updated list. For example, “2 of 2 approved tests passed. 1 new test skipped, not yet in the approved list.” The whole suite remains unverified in that example. No approval or exception is inferred. A new failure still appears with its own count and the real exit.

For other commands, “Exit 0. Test count unknown.” means the command started in a copy of the commit and returned zero. The recorder cannot establish which code the program loaded or how many tests ran. A timeout returns 124. Signal termination returns 128 plus the signal number. The record distinguishes both from a program that returned the same number.

## Which files and settings count?

The command uses a new private copy of the commit. Uncommitted edits are excluded. Both the original and final file checks compare tracked paths, modes, identities and contents. Newly created files are counted separately outside the committed ignore rules. A tracked symbolic link, submodule or archive transformation prevents a verified launch.

The observer was tested on Linux with Python 3.11.18, 3.12.3 and 3.13.18, each running pytest 8.3.4, 9.0.3, 9.1.1 and 9.2.0. Approval flags a pytest version outside this list. The command can still run, but coverage remains unknown. These results cover the versions listed here. Other interpreters and plugin combinations need their own checks.

For direct pytest, the copied project is the root. Settings or test helpers in folders above it are excluded. This can change the list compared with running pytest directly in a nested checkout. Review the displayed settings and test list. The approval screen shows explicit selection settings, including a choice that happens to match a runner default. A change to a reporting flag such as `-q` needs no new approval.

The copy's root and available source folders come first in the import path. This lets a project with an editable installation test its committed sources. The observer checks loaded modules and executed code. A project import from the working folder removes the pass line. The selected interpreter can still use its installed dependencies.

Ordinary source changes, added tests, a dependency update, a rebase or a different shell do not by themselves require fresh approval. Reapprove a changed command, approved setting names, selection rules, retry controls or collection plugins. Restore an unintended change instead. Review removed tests before accepting a smaller list. A tool update leaves earlier readable results dated and labelled. The current build does not silently judge them again.

The test result and clean-up are separate. A missing process-list observation is reported as “Clean-up could not be verified.” On macOS, the check covers members of the command's process group. A process that deliberately leaves that group can escape that observation. Linux also checks children adopted by the recorder where supported.

## Repeat the observer check

Use a disposable source export with a fresh home and a temporary directory outside the copy. The chosen interpreter and all four pytest versions must be cached locally. Run the following from the root of the export, then repeat with `3.12` and `3.13`.

```sh
uv run --offline --frozen python packages/evidence/tests/observer_matrix.py --python 3.11
```

The harness keeps its own interpreter. The project uses the selected Python. Each run checks a single approval across four pytest versions and runs the observer tests against each one.

## Limits and removal

This helps catch mistakes. A project can hide a new test before discovery. It cannot make a missing approved test count as passed just by leaving it out of discovery. Code that forges the runner's events can defeat the check. Run only offline code you trust. This command is not a sandbox.

Status reads local evidence only. It never runs tests or contacts a deployed system. An unfinished run, changed files, an unreadable record, an expired approval and missing review or live evidence are distinct. If a save fails, the last saved result keeps its original date. Use `harness decision verify` to inspect the local history.

Use `harness project off` to review and confirm removal of local consent. Status then says that checks are off here. Earlier records keep their dates. Inspect the history with `harness decision verify` or turn checks back on with `harness check approve`. Normal test commands, shared rules, private-name checks and Git protection remain available.
