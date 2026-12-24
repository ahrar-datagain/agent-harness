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

Use one `--env NAME` per application setting you need. The names stay in your private configuration. The command reads the values from the launching shell each time. The harness keeps values out of its own messages and records. Pytest writes directly to a personal terminal, redirected pytest output masks values of five or more characters, shorter values are not treated as secrets in that stream, and a private command with variables has its output suppressed. A missing setting prevents launch. Restore it and retry. The private home, loader, instrumentation and executable search controls are reserved.

Choose a private command during project setup for a different test program. Enter one direct, offline command during approval. You can quote arguments. There is no shell expansion, pipeline or automatic installation. Never enter a credential in the command. Private mode always reports only the command exit, even for a direct pytest call. For test counts, set the project’s suite to pytest with `harness project propose --suite pytest`, review the shared change and approve it locally.

The shared file can only say `python`, and many machines have no program of that name outside an environment. If your terminal has none on its path, approval proposes `.venv/bin/python` of this project and shows where it is before anything runs. Folders above the project are not searched. Without that one either, activate the project's environment and approve again.

The executable location is pinned locally. An agent's different search path cannot select a different interpreter. Restore a missing executable or approve its replacement.

For an optional test with a real substitute, use `--optional 3=1` during approval. The numbers refer to the displayed collection. Explain why test 3 may be skipped when test 1 passes. A substitute must actually pass. The exception lasts seven days by default, ending sooner if approval ends. Choose another period with `--optional-days`, up to the end of the approval. An approved skip has a separate line with its end date. Neither a skip nor an expected failure counts as a pass. After the exception ends the case is required again. You can run the suite as usual. Another skip then means incomplete coverage.

A recorded run keeps the judgment it received when it finished. Status tells you if an exception or approval has ended since then. If the approval ends during a run, the store refuses that finish. Status labels the unfinished attempt and can show the previous finish under the same approval with its own date.

## Read the result

Here is a two-test example where the test program itself exited successfully.

```text
1 of 2 passed. 1 skipped. Exit 0.
Coverage incomplete. Run the skipped test and check again.
```

`Exit 0` above belongs to the test program. **`harness check` returns 3 in this example.** For a saved test run, it returns 0 when all required and new tests pass and each optional test either passes or has a current approved skip with a passing substitute. If test 3 has an approved exception and test 1 passes, “2 of 3 passed. 1 skipped.” can therefore return 0. An expired exception, a missing substitute pass or an unapproved skip still returns 3 when pytest exits 0. Confirmed reported-only results follow the same rule. The displayed count still distinguishes observed passes from those reported by pytest alone. A successful saved result-only command returns 0. It returns 3 when the program succeeds but the check is incomplete or unsaved, 2 for usage or a refused launch, and the original nonzero program exit otherwise. The harness counts cases and attempts separately. It checks the original list, discovery, filters, retry settings and the program's actual exit. A missing, filtered, skipped or repeated required case cannot silently pass. A renamed test appears as one removed case and one new case.

New tests run immediately. They are reported separately until a person approves the updated list. For example, “2 of 2 approved tests passed. 1 new test skipped, not yet in the approved list.” The whole suite remains unverified in that example and `harness check` returns 3. A new expected failure also returns 3 even when pytest exits 0. An exception for an approved test never covers a new test. No approval or exception is inferred. A new failure still appears with its own count and the real exit.

For other commands, “Exit 0. Test count unknown.” means the command started in a copy of the commit and returned zero. The recorder cannot establish which code the program loaded or how many tests ran. A timeout returns 124. Signal termination returns 128 plus the signal number. The record distinguishes both from a program that returned the same number.

## Which files and settings count?

The command uses a new private copy of the commit. Uncommitted edits are excluded. Both the original and final file checks compare tracked paths, modes, identities and contents. Newly created files are counted separately outside the committed ignore rules. A tracked symbolic link, submodule or archive transformation prevents a verified launch.

The observer was tested on Linux with Python 3.11.18, 3.12.3 and 3.13.18, each running pytest 8.3.4, 9.0.3, 9.1.1 and 9.2.0. The main test suite also runs on Python 3.15 with pytest 9.2. Approval identifies a Python series outside those exercised. A tested patch release qualifies its minor series. Other stable patches in 8.3, 9.0, 9.1 and 9.2 are accepted on that basis. Other series, including 8.4, are untested. Approval warns outside the supported series and coverage remains unknown.

For direct pytest, the copied project is the root. Settings or test helpers in folders above it are excluded. This can change the list compared with running pytest directly in a nested checkout. Review the displayed settings and test list. The approval screen shows explicit selection settings, including a choice that happens to match a runner default. A change to a reporting flag such as `-q` needs no new approval. If pytest does not recognize a selection or retry setting, approval marks it “declared but not in effect”. Activating it later changes the approved settings.

A committed filter such as `-m 'not slow'`, `-k`, `--ignore` or `--deselect` shows how many cases it leaves out. Approve only the selection you intend to run. Checking an ignore rule may require an extra collection that loads the omitted tests. If pytest cannot collect an explicitly ignored file or folder, approval names it and asks you to confirm the exclusion. An error outside those exclusions still stops approval. A later change of filter or loss of a required test prevents a pass. If a marker or keyword filter leaves out additional cases, the command says how many more and returns 3 on a successful pytest exit.

The normal project root stays available. A folder called `src`, `lib` or `packages/*/src` can be a package, a namespace or a source folder. The check uses these folders and plain package locations in committed settings to look for evidence. Their names alone never change how Python starts. A qualified import such as `from src.logging import LEVEL` works alongside the standard library's `logging`.

During approval, “Imports from the copy” lists the folders in use and why. The observer uses the project's own pytest `pythonpath` setting, folders you select with `harness check approve --source DIR`, and the copied sources corresponding to an editable install or an installed build of this project. This includes a workspace member installed from a local project directory such as `packages/unit`. The tool adds project folders after the standard library and before installed packages. A folder placed on the path by the project's own test code remains that code's choice.

If a name could belong to the project or an installed package, approval shows both choices. Confirm to keep the installed package, or run approval again with `--source DIR` to choose the copy. Repeat that option for more folders. A change to the set of uncertain names requires review. If the project has an installed build with no matching source folder, or code was loaded from the working folder, review the import and choose its folder in the commit. A project that builds native code in place or runs tests across workers should use private result-only mode.

If pytest stops before its first report, read the diagnostic in the terminal and check the import folders and settings. A personal terminal shows pytest's own output during collection and execution. An agent cannot approve a suite. During a check its output follows the same screening as redirected output. No diagnostic text goes into the receipt.

### What the hook review covers

Pytest lets project files and installed plugins control collection, execution and reporting through hooks. Approval lists the project files, hook names, and installed plugins with their versions. The harness takes this inventory when collection finishes and checks it again at session end. A plugin that appears during execution is a gap even if it is later removed.

Changing a file containing a hook requires approval again, including an edit to a fixture in that file. Keep hooks in a small file apart from frequently changing fixtures. For a decorated hook, the review covers the project files identified by the wrapper chain, including the original implementation when the decorator uses `functools.wraps`. Adding a fixture-only file does not require approval. Adding, removing or upgrading an installed pytest plugin with hooks changes the suite. An approval from before hook review needs a fresh review with `harness check approve`. An implementation without an identifiable file cannot support a verified check.

### Which test bodies were observed?

On Python 3.12 and later, an observed pass requires the test function to start once and return normally. An observed body must be defined in its own test file. An imported function or an external decorator that hides the original function is reported only. Move the test definition into its test file or use `functools.wraps` so the original can be identified. Recursive calls within the same attempt are allowed. A second outer call, a passing report with no matching call, or an unfinished call takes the observed pass away. Doctests, property tests and items without an observable Python function need separate confirmation. A mixed run can say “2 of 2 observed tests passed. 1 reported passed without observation.” A change from observed to reported-only needs a new review.

On Python 3.11 and earlier the count comes from pytest because observing every call added about 40% to a computation-heavy 1,000-test run. On these versions a hook that turns a failure into a reported pass cannot be detected. The approved list, file comparison, module origins and exit checks still apply.

Ordinary source changes, added tests, a dependency update, a rebase or a different shell do not by themselves require fresh approval. Reapprove a changed command, approved setting names, selection rules, retry controls or plugins with hooks. Restore an unintended change instead. Review removed tests before accepting a smaller list. A tool update leaves earlier readable results dated and labelled. The current build does not silently judge them again.

The test result and clean-up are separate. A missing process-list observation is reported as “Clean-up could not be verified.” On macOS, verified cleanup means the first listing identified the group leader and a successful final listing found no group member left after the leader was collected. A process that deliberately leaves that group can escape that observation. Linux also checks children adopted by the recorder where supported.

## Repeat the observer check

Use a disposable source export with a fresh home and a temporary directory outside the copy. The chosen interpreter and all four pytest versions must be cached locally. Run the following from the root of the export, then repeat with `3.12` and `3.13`.

```sh
uv run --offline --frozen python packages/evidence/tests/observer_matrix.py --python 3.11
```

Run `observer_plugins.py` in the same folder for active coverage and async examples, or `observer_installs.py` for editable installs and a regular wheel. The optional `--workers` probe requires a locally cached pytest-xdist installation.

The harness keeps its own interpreter. The project uses the selected Python. Each run checks a single approval across four pytest versions and runs the observer tests against each one.

## Limits and removal

The check catches missing or filtered approved cases, skips, expected failures, repeated attempts and incomplete observation. It compares the commit, files, source origins, settings, hook files and plugins, and requires a complete saved report. A recorded result for another commit stays dated.

Review the commit itself for changes to a test body, a fixture or a module-level statement that replaces the code under test or patches the runner. Code in the test process can forge the observer’s events. Native code and tests hidden before they were ever approved are also outside this guarantee. Run only offline code you trust. The command provides no sandbox.

Status reads local evidence only. It never runs tests or contacts a deployed system. An unfinished run, changed files, an unreadable record, an expired approval and missing review or live evidence are distinct. If a save fails, the last saved result keeps its original date. Use `harness decision verify` to inspect the local history.

Use `harness project off` to review and confirm removal of local consent. Status then says that checks are off here. Earlier records keep their dates. Inspect the history with `harness decision verify` or turn checks back on with `harness check approve`. Normal test commands, shared rules, private-name checks and Git protection remain available.
