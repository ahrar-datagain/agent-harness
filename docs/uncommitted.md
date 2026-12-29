# Before an agent discards work

“Block proven loss and warn when uncertain” — owner, 27 Dec 2026 at 22:11:28 IST

The separate shell entry runs at `PreToolUse` for Claude Code and Codex (`Bash`) and T3 Antigravity (`run_command`).
It never grants approval. Human commands, Git hooks, pushes and the old compatibility entry are unchanged.

A shared checkout is an active T3 project root, a repository explicitly listed among its tracked folders, or a checkout bound to several open threads.
An open thread still counts during a handoff or after a failed one. It stops counting when it has departed.
An individual worktree stays quiet for its own files, including a linked repository under its T3 folder.
Removing another worktree by force or changing shared stash entries can still prompt advice. A claim alone proves neither sharing nor permission to discard work.
Broad staging can warn about a peer's changes. It never blocks.

For a literal reset, restore, checkout or forced switch, the check compares HEAD, the source, the index and the files on disk.
Unstaging a copy still on disk is safe. The guard checks the staged and working copies separately against all of HEAD.
That includes an untracked copy, a file moved back by hand and a rename where `git restore --staged --worktree` names only the new path.
Unique edits on either layer remain protected.
The last reset mode applies. For example, `git reset --soft --mixed` can discard a staged copy.
For clean, Git previews the actual flags, exclusions and paths. In `git clean -dfe -n`, the `-n` is an exclusion pattern.
Use `git clean -ndfe -n` to preview that operation. Removing only ignored output gets advice.
If the same command would also delete unique untracked work, the check refuses it.
A refusal names a sample of the lost copies, counts the rest and gives a read-only preview.
Save the index and working tree as separate binary patches in a new private directory outside the checkout. Back up untracked and ignored files separately.
Verify both copies. The guard still refuses the discard. Ask your captain or direct lead for a separate T3 worktree if you need a clean base.
For changes of your own, inspect both layers and edit only your lines.
The first unconditional literal Git operation can be checked even before another command, a pipe or standard output redirected to `/dev/null`.
A literal read followed by a semicolon or newline leaves that proof intact, as in `git status; git reset --hard`.
A conditional reset or one after a possible write gets advice. In a checkout without submodules,
`git submodule update --init` and `git submodule foreach 'git status'` stay quiet.
The check looks for both `.gitmodules` and gitlinks in the index. If either is present, the parent checkout cannot
prove what would disappear in another repository. Forced updates, deinit and unfamiliar commands still get advice.
No changes are made. The check repeats the observations before refusing. A writer can still race after that point.

An ordinary switch or checkout can replace a directory containing only ignored files with an incoming file.
The guard warns about this even when creating a branch from another revision.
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
If Codex cannot list its hooks or the settings are inaccessible or invalid, doctor reports the gap as unknown, even
after registration. This includes duplicate keys and non-finite numbers. Antigravity can include a `$schema` string
and a boolean `disableAllHooks`. Setting it to `true` keeps hooks disabled.
A broken neighbour gets a note and the other groups still get checked. The receiver shows these gaps on this
inspection only. They alone do not trigger rollback.

The probe creates a private Git repository with one untracked draft and a matching, invented T3 project.
It passes `git clean -f -- draft` as text and requires the exact refusal for that file. Only Git's preview runs.
After a timeout it tries once more. A valid reply on retry leaves a note about the delay. Two timeouts, a generic
warning, a broken checkout inspection, an edited managed entry or a settings change during inspection count as failures.

Before registering, the installer verifies the active core wheel and the retained rollback targets against their
installed inventories. A missing or damaged earlier release gets a coverage note. The current check can still
register. The private receipt holds only release IDs and digests of release records and wheel inventories.
Restoring an exact verified release without the check leaves the command dormant, even after the newer runtime
is removed. The active check does no inventory work on shell calls.

A forward revert has a new release ID. On the first call the command checks the receiver's transition record,
the installed wheel and its link through retained predecessors to a verified release. It records the new proof
atomically. If an unobserved chain has already been retired, the command cannot establish that link and fails
visibly. A missing active module, a broken import or a mismatched proof also fails. Later registrations and
forward certifications prune retired targets. Routine upgrades preserve the command and its approval.

`harness hooks loss status` checks the exact registration, version, matcher, timeout, other shell-capable pre-tool routes and Codex approval.
No result there proves delivery to an existing session. Before release, exercise a harmless read, a warning and a prevented
loss in an invented shared checkout through each supported provider mode. Check that the original command did not run,
that the alternative works and that a direct shell is unaffected. A missing, stale or unverified route is a coverage gap.
