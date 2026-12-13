# Set up a local check

Run `harness project propose` in a Git working folder. A maintainer does this once for the team. The preview reads committed test settings as data. It runs no project code and makes no Git changes until you choose to save the proposed file.

## Review the proposal

A unique pytest setup suggests `python -m pytest -q`. When setup is ambiguous, choose `pytest` or `private` in the preview. You can also name the choice up front.

```sh
harness project propose --suite pytest
harness project propose --suite private
```

To switch an existing setup, use the same commands. Review the difference, save it, commit the shared file and approve the new suite. The proposal keeps the original IDs, comments and other settings.

A private suite leaves the shared command list empty. Choose the actual command locally during approval. Only its exit is reported. The shared recipe accepts the exact direct pytest command. Keep executable paths, arguments and environment settings out of the shared file.

If your team already has a tenant identifier, pass its approved 64 lowercase hexadecimal characters with `--tenant`. New identifiers are random. Repeating the proposal preserves existing identifiers and unrelated settings. Review the entire preview for private information. At **Save for review?** press Enter to leave the checkout alone or type **y** to save. The command never stages or commits anything. Review and commit `.agent-harness/project.toml` with the team. A saved draft cannot enable recording.

For a team that keeps the descriptor outside Git, use `harness project propose --external FILE` with the approved TOML file. Confirm the preview to save that exact descriptor in your private configuration for this checkout. Repeat on each independent checkout. Relative paths and links to parent directories work. The descriptor itself must be a regular file with one link. Avoid keeping competing copies in Git and private configuration.

## Approve on this machine

Run `harness check approve` yourself in a normal terminal. On an unfamiliar checkout, choose **Join** to use the agreed IDs or **separate** for a fork. Separation previews new identifiers for review first. Commit the new shared file before returning to approval. Nothing joins automatically.

Review the selected local suite, collection, privacy choice and end date before approving. Collection can execute project code. A terminal opened by an agent, piped input, a declined prompt or end of input cannot authorize a change. If the optional private-name list is absent, decide whether to use built-in checks alone. Restore any previously required list if it goes missing. The private-name list is the one file below the application configuration folder that may be a symbolic link to a regular file; every other file and folder below it must not be a link.

Independent checkouts with the same IDs can access the same history under the same local profile after approval. Each has its own consent and results. Linked worktrees share consent for identical settings but keep separate results. Another user or machine has a separate history. Confirm again after moving or replacing the main checkout. A nested repository, including a checked-out Git submodule, uses its own settings. Run the command inside the submodule to select it.

A conflict between accepted IDs, or a staged or edited project file, stops recording. Resolve the file with the team once and use the accepted version. If the project itself changed, turn off the old local enrollment before joining the newly agreed project. Older records stay separate.

## Stop recording

Run `harness project off` to see which options will be removed. Use `harness project off checks` to name checks explicitly. Confirm with **y** to stop future recording in this checkout and its linked worktrees. A check already launched can finish running, but it can no longer publish under the old consent. Results already recorded keep their dates. Shared settings, Git protection and shared rules are unchanged. Run your ordinary test command at any time.

Local approval helps prevent mistakes. It cannot prove who was at the terminal or grant permission to deploy.

## Check the records

Run `harness decision verify` in an enrolled checkout to inspect its local history. After `harness project off`, verification uses the retained local project even if you have switched branches or edited the project file. Verification reports problems and leaves the records untouched. Exit 3 means at least one record needs attention. This operation never approves or runs tests.

For offline administration or before first enrollment, supply the complete selection.

```sh
harness decision verify --tenant "$TENANT" --project "$PROJECT" --denylist "$LIST"
```

Use the reviewed IDs and the path to your private-name list. Outside an enrolled checkout, `--state-dir` can select an existing state folder. A configured checkout rejects conflicting selectors. Inspect a different history from outside that project.
