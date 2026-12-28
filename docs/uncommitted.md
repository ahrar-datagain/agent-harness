# Before an agent discards work

“Block proven loss and warn when uncertain” — owner, 27 Dec 2026 at 22:11:28 IST

The separate shell entry runs at `PreToolUse` for Claude Code and Codex (`Bash`) and T3 Antigravity (`run_command`).
It never grants approval. Human commands, Git hooks, pushes and the old compatibility entry are unchanged.

A shared checkout is an active T3 project root, a repository explicitly listed among its tracked folders, or a checkout bound to several open threads.
An individual worktree stays quiet for its own files, including a linked repository under its T3 folder.
Removing another worktree by force or changing shared stash entries can still prompt advice. A claim alone proves neither sharing nor permission to discard work.
Broad staging can warn about a peer's changes. It never blocks.

For a literal reset, restore, checkout or forced switch, the check compares HEAD, the source, the index and the files on disk.
Unstaging a copy still on disk is safe. The guard checks the staged and working copies separately against all of HEAD.
That includes an untracked copy, a file moved back by hand and a rename where `git restore --staged --worktree` names only the new path.
Unique edits on either layer remain protected.
For clean, Git previews the actual flags, exclusions and paths. Removing only ignored output gets advice.
If the same command would also delete unique untracked work, the check refuses it.
A refusal names a sample of the lost copies, counts the rest and gives a read-only preview.
Save the index and working tree as separate binary patches in a new private directory outside the checkout. Back up untracked and ignored files separately.
Verify both copies. The guard still refuses the discard. Ask the lead for a separate T3 worktree if you need a clean base.
For changes of your own, inspect both layers and edit only your lines.
The first unconditional literal Git operation can be checked even before another command, a pipe or standard output redirected to `/dev/null`.
A literal read followed by a semicolon or newline leaves that proof intact, as in `git status; git reset --hard`.
A conditional reset or one after a possible write gets advice. In a checkout without submodules,
`git submodule update --init` and `git submodule foreach 'git status'` stay quiet.
The check looks for both `.gitmodules` and gitlinks in the index. If either is present, the parent checkout cannot
prove what would disappear in another repository. Forced updates, deinit and unfamiliar commands still get advice.
No changes are made. The check repeats the observations before refusing. A writer can still race after that point.

A pull can replace ignored files in a shared checkout. Before a fetch, the guard cannot know the incoming paths.
It warns if the merge directory contains ignored files, even alongside ordinary untracked files in the same folder.
Ordinary untracked files alone do not cause that warning. Advice about a later destructive command still appears.
A fetch with `git -C` or `env -C` leaves the shell in its original directory.
To check a fast-forward, fetch separately, inspect the incoming changes and use
`git merge --ff-only --no-overwrite-ignore <fetched-ref>`. Git then stops if an ignored file would be overwritten,
including when an incoming file would replace a whole directory of ignored files.
For a known fast-forward, a new file matching an ignore pattern is safe when nothing local is in its way.

Check `git diff --cached` and `git diff` separately before merging with autostash enabled.
The current branch's `branch.<name>.mergeOptions` can turn `merge.autoStash` on or off.
Even if Git stops at an ignored file, reapplying the working copy can lose a different staged version.
The check warns about that risk when a fast-forward can advance. A fetch in the same request can change the target.

Unknown directories, ambiguous shell sequences, unsupported options, conversions, conflicts, incomplete reads and changes during
inspection give advice only. A hook that cannot start or times out may give no answer at all. The check runs independently of the
listener and reserves two of the provider's five seconds for startup and failure reporting.

## Registration and release

Use `harness hooks loss show` to inspect the exact entry for the installed version. After release clearance, the normal installer appends the check to the managed provider homes through the existing settings editor.
`harness hooks loss add` uses the same editor for manual repair. `remove` takes out only its owned entry.
Use `--agent claude`, `--agent codex` or `--agent antigravity` for one provider. Codex requires a person's review under
`/hooks`. No setup or repair grants trust. Disabled or edited entries require review.
An older guard entry stays in place and is reported for review even after the new check is registered.
The installer reads back the harness entry separately. Another shell hook stays in place and its behavior still needs review.
If Codex cannot list its hooks, the adapter times out, or the settings are inaccessible or invalid, doctor reports the
gap as unknown, even after registration. The receiver shows it on this inspection only. That alone does not trigger
rollback. The probe passes a stash operation as text and requires the specific advice about a shared stash. It never
runs that operation. A generic warning, a broken adapter, an edited managed entry or a settings change during the
check still counts as a failure.

When upgrading from a release without this check, the installer verifies the two core wheels before registering the
command. It records the predecessor and its wheel inventory digest under the private loss state. Restoring that exact
release leaves the command dormant, even if the old receiver performs the rollback and the newer runtime is later
removed. An active release missing its module still fails. The command and its approval stay the same across routine
upgrades. A later registration drops evidence for rollback targets the receiver has retired.

`harness hooks loss status` checks the exact registration, version, matcher, timeout, other shell-capable pre-tool routes and Codex approval.
No result there proves delivery to an existing session. Before release, exercise a harmless read, a warning and a prevented
loss in an invented shared checkout through each supported provider mode. Check that the original command did not run,
that the alternative works and that a direct shell is unaffected. A missing, stale or unverified route is a coverage gap.
