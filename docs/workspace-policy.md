# Workspace policy

Put `.harness.toml` in the repository root or the plain folder that owns
a group of repositories. Run `harness doctor --workspace .` to see the
effective reviewer roster and UI requirements. New commands read changes
immediately. A running command uses its original policy snapshot.

The container file governs its members, including linked checkouts. An
omitted section takes its default even if a member file defines it. The CLI
warns when it finds a shadowed policy. A link to the same file is fine.
Existing `.harness-review.json`, `.harness-work.json` and
`.agent-harness/config.toml` files can supply missing sections at the
owning location. Use one spelling of each setting.

Upgrade the installed harness and any checkout-local commands before adding
new settings to the shared file. Test the proposed file with
`harness doctor --workspace .` on each supported build before activating it.
If you roll back, restore the previous policy file first, then the previous
harness build. A linked checkout cannot supply its own policy when the
owner has none.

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
  Without either, the review is advisory and an evaluation of that author's
  capture is refused with `work_provenance_incomplete`. A landing can proceed
  without a suggested reviewer unless another gate explicitly requires review.
- `[leak]` defaults to blocking private names. See
  [private workspace checks](protect-a-repository.md#private-workspace-checks).
- `[memory]` says who gets a project's notes and when a status note counts as old. In a folder of repositories without a policy file, each repository's own table holds for its
  notes. See [notes found by asking](memory.md#who-gets-what).
- `[walks]` accepts `recordings`: `"colophon"` (default) keeps the recordings
  of a walk with its page, `"bucket"` puts them into
  [the owner's bucket](walks.md#recordings-in-your-own-bucket).
- `[parity]` governs [checkout readiness and cleanup](parity.md).
  `[handoff]` accepts positive integer thresholds in `observed_events`,
  `boundary_events`, `age_minutes` and `interval_minutes`.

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
still be used. A missing reviewer suggestion does not prevent a landing.

## Check UI evidence before capture

`[ui]` accepts `require_visual_proof`, `require_visual_review`,
`require_walkthrough` and `require_evaluator`. Each defaults to false.
Review requires proof. Evaluation requires a walkthrough. Set `base_url`
to an absolute HTTP(S) URL. A relative `version_url` resolves under that
base as a directory. A leading slash starts at the origin root. A
scheme-relative URL is rejected. For separate repositories use
`frontend_repo` and `backend_repo` to identify their workspace keys.

```toml
[[ui.assertions]]
kind = "range"
field = "totals.count"
min = 0
```

The loader checks the kind, required fields and value types before capture.
Supported kinds are `equals`, `range`, `sum`, `partition`, `dom_present`,
`dom_absent`, `persisted_after_reload`, `permission_denied` and
`independent_calc`. Actual observations are checked during the walkthrough.

A malformed file, an unknown option in a recognized table or an invalid
value stops submission, completion, landing, consultation and UI commands
with exit 1. Correct the reported key or line and retry. A newer top-level
table produces a warning so different harness versions can coexist.
Radar reports policy problems at session start and remains advisory.
