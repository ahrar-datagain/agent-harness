---
name: "checkout-audit"
description: "Use before syncing, cleaning or switching a shared checkout, or to identify local work at risk. Inspect branches, files, patch equivalents and active owners. Make no changes."
---

# Checkout audit

Before a sync, cleanup or branch change, answer **what work might be lost
or disrupted?** Inspect a trusted checkout in place. This skill never
fetches, switches, writes to the index, stashes, discards, deletes, pushes
or approves cleanup. A separate instruction to act still follows project
rules, ownership and permission checks.

## Establish the target

Identify the checkout, current branch or detached commit, requested branch
and intended remote from project settings and the user's request. A missing
branch is a finding. Do not silently substitute the default branch. Confirm
the remote's identity and current tip with an approved read-only source
when available. Local tracking refs can be stale.

## Inventory before proposing a change

1. Follow the [local Git procedure](references/git.md). With the harness
   environment installed, use the [audit helper](scripts/audit.py). It
   batches reads without contacting a remote. Use the manual checks if
   the helper or a Git capability is unavailable. Never run project filters
   or untrusted repository code just to perform an audit.
2. Separate staged, unstaged, conflicted, untracked, ignored and hidden
   index entries. Inspect local-only commits across branches, detached
   work, existing worktrees, stashes, ongoing operations and submodules.
   Keep names and paths private. Never open secrets or report raw diffs.
3. For each affected branch, verify the intended upstream and compare
   commit IDs, then look for the same change under another ID. Inspect
   later reversions, merges, conflicts and squashes. Similar patches can
   still differ in effect. Preserve anything unresolved.
4. Check the existing claims, editor or agent activity and running jobs.
   Match entries to an owner using current evidence. Neither Git authorship
   nor an idle terminal establishes permission. Check with the responsible
   lead if ownership is unclear.

## Return a read-only risk report

List the exact target and observation time, sources, differences, work
known only locally, possible equivalents, owners and blind spots. For the
specific proposed operation, explain which items could change, which would
survive and which are unknown. Highlight a dirty or conflicting path even
when branch tips match. If refs, files or ownership move, refresh the
affected facts before acting.

Stop after the report. An empty diff, an old backup or a matching patch
does not make data disposable. No audit result authorizes deletion.
