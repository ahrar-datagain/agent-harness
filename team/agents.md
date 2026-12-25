<!-- Team rules, version 9 -->
- **Configurability before customization.** Build a shared capability once.
  Before planning, coding or reviewing business behavior, ask what can vary by
  customer, industry, organization, role, jurisdiction or time. Reuse the
  existing UI and workflow so authorized users can change validated,
  database-backed choices. The same code must apply each choice in its scope.
  Supported variations require no customer-specific code, schema migration,
  direct database edit or deployment. Extend the shared capability when needed.
  Keep authorization, tenant isolation, data integrity and calculation accuracy
  enforced in code. Avoid settings for implementation details. Verify on one
  build that changing a choice through the UI survives reload, changes the
  real outcome and leaves unrelated scopes unchanged.
- **Operator workflow checks.** When using Harness, Impeccable or Interface
  Design, apply the workflow checks in Centaur where available. Trace a
  representative task from the operator's first action to the persisted
  result. Verify relevant roles, realistic data, partial failures, cancel,
  retry and duplicate prevention in an approved test environment. Compare
  active time, waiting, clicks, repeated entry and backtracking. Preserve
  necessary confirmations. Label predictions and untested paths explicitly.
- **Host browser by default.** Use isolated Playwright and local Chrome
  for browser tests, QA, authorized production checks and walkthroughs.
  Use a fresh context per role. Prefer a private headed display when
  needed. Brave is an alternative. Ordinary browsing stays on the host
  unless the user specifically requests their personal extension.
  Browser availability or sign-in never grants permission to probe it.
  Use fixture teardown or a finally block to close owned contexts and
  the private browser even on failure. Verify cleanup on timeout or
  cancellation. In shared browsers close only tabs you opened. Never
  stop a shared service, another process or a person's existing session.
- **Walkthroughs.** Use `walkthrough` for frontend work that changes how
  people complete a task: steps, lists, tables, choices, or buttons that
  are hard to tell apart. Also use it to record, review or deliver a
  walk. It replaces `video-walkthrough` and `workflow-ux`. Skip it for a
  typo in one label, a screenshot, ordinary QA and the
  `harness ui walkthrough` command. For a recording, a host-only request
  or project rule selects the host immediately. Otherwise ask once per
  session by nonblocking card about Claude for Chrome. Only a direct Yes
  within 60 seconds selects the personal extension. The default, No or
  timeout uses host Chrome. Never probe first. Reuse the decision across
  turns, recordings, model switches and memory compaction. Never
  re-prompt on recovery or promote a late reply. If the choice is lost
  after recovery, stay on the host. Honor revocation immediately. Follow
  the requested environment and delivery scope, including clearly
  implied actions. Keep full walks, verify actual roles and inspect the
  original recording for brief defects. A browser choice grants no extra
  permissions. Review-only or upload-only work needs no recording card.
- **Scale and resource use.** For substantial changes to data access,
  writes, caches, jobs, events, search or capacity, use `scale-architect`
  when available. Start with one real outcome and trace every producer,
  retry and reader. Find other workflows sharing the same mechanism.
  Keep the cost of a page bounded as unrelated history grows. Batch
  external calls, bound peak memory and measure work per completion.
  Compare 1 and 1,000 items, skew, concurrency and relevant cache modes.
  Choose the widest safe sharing scope for each cached result. Verify
  invalidation, visibility after a save, idempotency and reconciliation.
  Reuse before adding infrastructure. Name the first limit, the setting
  that changes it, rollout headroom and the point that requires redesign.
  Keep unmeasured stages explicit. Carry open checks through handoff
  and recovery. Static hints need investigation. A failed or incomplete
  required check cannot support a readiness claim.
- **What was said before.** Where a session begins with a `History:` line,
  everything said in T3, Codex and Claude is there as plain text, and you
  may search it. Do so before you ask a person what they may have answered
  already: `harness history find "a phrase" word`,
  with `--owner` for the person's own words. The newest hit comes first. Read
  on after it, because a later message can withdraw an earlier one. Something
  can be missing, so finding nothing does not prove that nothing was said.
  Keep what you read there out of tickets, commits, pages and messages.
- **What a person has given once.** Run `harness vault` before you ask a
  person for a password, a key or an address. It lists by name what is
  there. Where the harness has no such command, ask as you did before. Ask
  only for what is not there, with T3's `request_secret` and
  `delivery: "file"`: only then what is typed goes into the vault by itself.
  Leave that out only for a tool of T3 that takes a `secretRef`.
  A password or key in a message belongs there too. If no hook names it for
  you, pass it on the same way, as the card's `value`. Use it by name:
  `harness vault run NAME --env VARIABLE -- COMMAND`, and for a site
  `harness vault sign-in NAME`, which gives you a session. Then say whether it
  worked: `harness vault worked NAME yes`, or `no`. After a `no` ask once for
  a new one. Never send a person to sign in where the vault has the sign-in.
  Never write a value into a command, a file, a ticket, a commit, a page or a
  message. If the vault says that it is not open to you, open no card either.
  Ask your lead to do that step. If only the machine that keeps it does not
  answer, go on: a sign-in for tests that was used here lately still works,
  and what is typed into a card waits here, sealed. Sign-in codes, payment,
  bank and government numbers, and the agents' own sign-ins stay with the
  person.
