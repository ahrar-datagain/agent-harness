# Workspace policy

Put `.harness.toml` in the repository root or the plain folder that owns
a group of repositories. Run `harness doctor --workspace .` to see the
effective reviewer roster and UI requirements. New commands read changes
immediately. A running command uses its original policy snapshot.

The container file governs its members, including linked checkouts. An
omitted section takes its default even if a member file defines it. The CLI
warns when it finds a shadowed policy. A link to the same file is fine.

A link counts as the file itself only in the folder of a T3 thread: all
checkouts in the folder come from one project, and the link leads to the settings
of that project. T3 puts it there. Any other link is refused (`reason=link`), also
one in place of the folder `.agent-harness`, and the command says where it leads.
Otherwise a folder could take over what the settings of another project allow.
The same goes for `.harness-sensors.json`: if it is refused, all rules hold.

Existing `.harness-review.json`, `.harness-work.json` and
`.agent-harness/config.toml` files can supply missing sections at the
owning location. Use one spelling of each setting.

Upgrade the installed harness and any checkout-local commands before adding
new settings to the shared file. Test the proposed file with
`harness doctor --workspace .` on each supported build before activating it.
If you roll back, restore the previous policy file first, then the previous
harness build. A linked checkout cannot supply its own policy when the
owner has none.

## Which folder is the workspace

Claims, locks, work items and these settings belong to a workspace. For a
session in a repository that is one of two folders: the repository or the
plain folder around it. The folder around it is the workspace if one of these
holds:

- **It has a mark:** a `.git` or a `t3.json`.
- **Its repositories belong together:** it holds at least two different ones
  and does not merely hold projects beside each other.

A folder without a mark merely holds projects if one of these holds. Then each
repository in it is a workspace of its own:

- It is the home folder, or its `Documents`, `Desktop` or `Downloads`. This
  holds with a mark too: whoever keeps the settings of their home in Git has
  every project in that repository.
- Something in it is a workspace of its own: a folder with several
  repositories, or a plain folder with a `t3.json`. Linked worktrees do not
  count, they belong to their main checkout.
- It holds more than 1,000 folders, or more than 10,000 entries in them.
  Nobody looks further.

A `.harness.toml` in any other folder with several repositories always keeps
them together. **One case cannot be told apart:** single repositories in a folder
such as `~/code`, unrelated and with nothing else beside them, count as one
workspace.

A session in a plain folder that is in no repository, such as `docs/` beside the
repositories of a project, belongs to the marked folder around it. If there are
repositories that belong together on the way to it, it belongs to their folder.
Without any it is on its own. A mark in the home folder, in its `Documents`,
`Desktop` or `Downloads`, in `/tmp` or at the root of a disk counts for nothing
that lies in it. Inside of a repository a `t3.json` counts only if the folder has
repositories of its own. One that doesn't count hides none further out.

In a folder with more than 1,000 others nobody asks each of them whether it is a
repository, because every hook would pay for it. So without a mark such a folder
is no workspace of the repositories in it.

**A file name that you type** belongs to the folder where you type it. If it
isn't there, it is named from the workspace. With `--workspace` it always is. A
name without a folder in what a hook reports belongs to the folder of the hook.
In both, `link/..` is the folder that holds what the link leads to, as for every
other program.

The folder of a T3 thread has no mark of its own. It goes the way of the folder
that its checkouts come from.

### What is kept for the folder around

A session can also stand in the folder around a repository, and that folder can
have been the workspace until now. What such a session holds counts in the
repository too:

| Kept for the folder around | In the repository |
|---|---|
| A claim on one of its files | seen, and released by whoever made it |
| A lock | seen, refused to others, renewed and released by whoever has it |
| A reserved migration number | seen, and closed by whoever has it |
| An open work item about one of its files, or without files | shown, with the command to go on |

A work item stays in the folder it was started for, because its files
are named from there. Go on with it there:
`harness work --workspace=FOLDER status`. A project with several repositories
was always a workspace of its own, so it sees only the claims.

The other way round nothing is shown: a session in the folder around does not see
what is held in a repository. So both can have a lock of the same name. Whoever
renews it in the repository is refused and hears who has the other one.

**A lock from before an update:** until 27 December 2026 a plain folder such as
`docs/` had locks of its own. One that was taken there counts for `harness lock`
in that folder until it ends, and is renewed and released there. A new one is for
the whole project. After going back to an older version, that one doesn't see it.
So before you go back, wait until `harness lock status` shows none there. Claims
from before aren't shown. They come again with the next edit of whoever has them.

If a store of the folder around cannot be read, hooks go on with what the
repository holds, and the brief names the file. Commands that decide by it stop.

## When nobody can say which file holds

The harness knows a folder of repositories only by its repositories. If one
of them cannot be read and the folder's file does not hold without it, or if
the `.git` of a linked worktree cannot be read or does not lead to a checkout
that is there, another file would silently take over. So the harness names
that folder and says that it is in doubt. Open, repair or remove the folder.
Until then:

- **Whatever decides or writes by a setting stops** with
  `workspace_policy_unreadable` and exit status 3: `verify`, `land-check`,
  `consult`, `gc --fix`, `migration next` and `give`, `work start`, `verify`,
  `submit` and `done`.
  `work start` stops with `--project` too, because an item started in doubt
  may be saved where nobody finds it later. `work sync` and `config` stop only
  where they need the project key from the file. With `--project` they go on.
- **Private names are checked** as with `private_names = "block"`, and one
  line says why. Project notes are given to nobody.
- **What only shows something goes on** and says it: `doctor`, `brief`,
  `radar`, `stats`, `gc`, `migration status`, `work status`, `work context`,
  `ui routes` and `verify --unmapped`. For `doctor` it is something
  to do, so it ends with exit status 3. No hook ever stops.

For a repository, others are read for this only where the file of the folder
around is there and does not hold. A folder in no repository can lie in a task
folder, which has the rules that its worktrees lead to. So the lookup asks the
repositories in that folder and in each one above it, up to the one with the
rules. It is in doubt if one of them cannot answer: its `.git` cannot be read,
or names a worktree whose main checkout is gone. One that leads to anything
else, such as a copied submodule, has answered. For the folder that has the
rules itself, one answer is enough. A closed folder of another user counts as
no repository.

A name in the path that looks like a secret is not printed.

For whoever adds a command: `workspace_policy.location` and every function
that reads a table refuse in doubt. Code that decides nothing and writes
nothing runs in `workspace_policy.only_shows()`.

## Select the rules

- `[work]` accepts a ticket project key in `project`. The explicit project
  flag takes precedence. Saved project settings and unambiguous name
  matching are fallbacks. Older `[colophon]`, `[tickets]`, `project_key`
  and `colophon_project` spellings remain available.
- `[review]` (also `[consult]`) accepts `cross_provider_review` (default
  true), `high_risk_paths` and `[[review.allowed_models]]`. Use a T3 instance
  and a `line` from `harness roster`, optionally with `effort`. Use
  `line = "default"` to follow the provider's current default. Each consult
  resolves the model and its effort option from the local catalog. It warns
  after 24 hours or when lowering a shared effort tier to the available maximum.
  An exact `model` with optional string or boolean `options` stays pinned,
  even for the legacy value `model = "default"`. Keep raw options on pins only.
  On an individual
  model entry, `exclude_paths = ["restricted/", "src/private.py"]` excludes
  those workspace-relative files or subtrees from that model. Use literal
  prefixes only. One matching path excludes the model for the entire packet,
  including alternate choices. When the author cannot be detected, pass
  `--author-provider` to `harness consult`. On a host that serves two
  vendors' models, the author's family comes from its model: pass
  `--author-model`, or run from a thread whose model the host records.
  Without either, the review is advisory. `land-check` goes on
  without a suggested reviewer unless another gate explicitly requires review.
- `[leak]` defaults to blocking private names. See
  [private workspace checks](protect-a-repository.md#private-workspace-checks).
- `[memory]` says who gets a project's notes and when a status note counts as old. In a folder of repositories without a policy file, each repository's own table holds for its
  notes. See [notes found by asking](memory.md#who-gets-what).
- `[migrations]` names the published lines and what a placeholder number looks
  like. See [everybody's migrations](migrations.md#settings).
- `[neighbours]` accepts `ignore`, the files that everybody touches. Who shares one of them is told nothing. See
  [who works where](neighbours.md#files-that-everybody-touches).
- `[copies]` accepts `lines`, `old`, `paths`, `file_mb` and `piece_mb`: what counts as finished and how much goes into the
  [copy of unfinished work](copies.md#settings).
- `[moves]` accepts `stay`, a list of threads by their ID that go to no other provider and to no other machine
  ([an empty account](desk.md#an-empty-account)).
- `[pull_requests]` accepts `trouble_hours`, `quiet_days` and `review_days`: after how long without anything from us an
  open pull request of ours counts as [forgotten](pull-requests.md). From `old_days` on they stand in one line together.
- `[walks]` accepts `recordings`: `"colophon"` (default) keeps the recordings
  of a walk with its page, `"bucket"` puts them into
  [the owner's bucket](walks.md#recordings-in-your-own-bucket).
- `[parity]` governs [checkout readiness and cleanup](parity.md).

For example, to follow the provider default while keeping a fixed effort request,
add this table to the owning workspace policy.

```toml
[[review.allowed_models]]
providerInstanceId = "codex"
line = "default"
effort = "high"
```

Provide eligible alternatives for the authors who use this workspace. An
explicitly requested instance that cannot resolve reports an error. For ordinary
selection, a failed lookup is reported and the remaining eligible entries can
still be used. A missing reviewer suggestion stops no `land-check`.

## Pictures of a page

`[ui]` accepts `require_visual_proof`, `require_visual_review` and
`require_evaluator`. Each defaults to false. Review requires proof.
`harness ui attach` hands the pictures in, and `route_specs` names the design page that belongs to each address. For
separate repositories use `frontend_repo` and `backend_repo` to identify their workspace keys.

**Some settings do nothing any more:** `require_walkthrough`, `assertions`, `storage_state`, `spec_storage_state`,
`frontend_sha_field`, `backend_sha_field`, `deployment_id_field`, `wait_ms`, `max_console_errors` and
`auth_path_patterns`. They belonged to a browser that the harness drove itself until December 2026. A file that still has them is
in order, and `harness doctor` names those it finds. A walk goes out with [`harness ui publish`](walks.md).

A malformed file, an unknown option in a recognized table or an invalid
value stops submission, completion, `land-check`, consultation and UI commands
with exit 1. Correct the reported key or line and retry. A newer top-level
table produces a warning so different harness versions can coexist.
Whoever leads the project has it on their desk once, and `harness brief` and radar name it. An agent hears it from the command that refuses.
