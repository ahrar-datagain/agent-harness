# Local Git evidence

Use an approved, trusted project directory with normal Git settings. Even
read-only inspection can run external clean filters in a repository that
configures them. If trust is unclear, stop at the available evidence.

## With the harness installed

Run from the target checkout root with the Python interpreter in the
harness environment. Replace `$HARNESS` below with its local checkout path.
The helper uses the harness's bounded Git reader. It requires the installed
`harness-core` package and Git with porcelain v2 and NUL worktree output.

```sh
"$HARNESS/.venv/bin/python" -I -B "$HARNESS/skills/checkout-audit/scripts/audit.py"
```

By default compare the current branch with its configured remote-tracking
ref. For a different target, pass `--against` followed by the exact local
tracking ref, for example `refs/remotes/upstream/release`. Use `--paths`
only for a private inspection of filenames. Branch names and commit IDs
are private too. Never relay the raw JSON externally.

Exit 0 means the local comparison was computed, even for a dirty checkout.
Exit 3 means evidence is incomplete. Exit 2 indicates incorrect usage.
`unreadable_names` among the gaps means that Git leaves out branches that
it cannot read, so commits that lie only there are missing in the lists.
`unreadable` names them, with `?` where nobody can say which. `harness radar`
gives the command that brings one back. Unknown counts stay unknown. Neither exit 0 nor a local match proves the
current remote state, active ownership or permission to change files.

## Without the helper

Use bounded, read-only Git commands in the same trusted root. Use Git's
no-lazy-fetch mode where supported. For a partial clone with unknown
network behavior, defer missing-object reads.

- Use [status](https://git-scm.com/docs/git-status) with
  `--no-optional-locks` as a Git option and
  `--porcelain=v2 --branch -z --untracked-files=all --ignored=matching`.
  Preserve both columns of the status. Ignored entries may be directories.
- Use [ls-files](https://git-scm.com/docs/git-ls-files) with `-v -z` for
  assume-unchanged or skipped paths. Check [worktree metadata](https://git-scm.com/docs/git-worktree)
  and stash references. Do not assume the state of another working directory.
- Resolve local tips, upstream names and cached remote tips in one
  [reference listing](https://git-scm.com/docs/git-for-each-ref). Use
  [rev-list](https://git-scm.com/docs/git-rev-list) on pinned IDs to find
  commits absent from cached remotes and differences on both sides.
  `git rev-list --cherry TARGET...HEAD` marks equivalent non-merge patches
  on the local side. Account for merge commits separately. By hand, Git goes
  by commit dates there. After a machine whose clock was behind has made
  commits, it can match a patch with one that was published and taken back.
  The helper leaves those out.
- That listing leaves out names that Git cannot read, some of them without a
  word. `git refs verify` finds those, and writes nothing.
- Repeat the inventory if the view changes. Local status describes paths
  and states. It cannot detect every content change within an already dirty
  path. Recheck exact contents and owners before any separately authorized
  operation.

The report lists local `branches`, configured `upstreams` and
`cached_remotes` together. Compare their pinned tips before examining
individual differences. `comparison` covers the current checkout against
the selected target. `absent_from_cached_remotes` covers commits reachable
from local branches and registered worktree tips, excluding commits reachable
from any cached remote. This set can differ from the commits missing on
the intended branch. Tags, reflog-only objects and stash contents require
separate evidence when relevant. The helper counts stash entries only.

**Example.** A rebased commit has a patch match. A local merge and two
untracked drafts have no matching evidence. Report the patch as a possible
equivalent and preserve the other three items. If the remote is unavailable,
its current state remains unknown.
