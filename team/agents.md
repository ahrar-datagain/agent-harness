<!-- Team rules, version 4 -->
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
- **Video walkthroughs.** Before the first recording in a session, use
  `video-walkthrough` and ask once by a nonblocking card whether to use
  the Claude for Chrome extension in the person's own browser. Only a
  direct Yes within 60 seconds selects it. No, timeout or unavailable
  consent means isolated Playwright with Chrome or Brave on the agent
  host. Do not query or open the extension first. Reuse the decision
  across turns, recordings, model switches and memory compaction.
  Never re-prompt on recovery or promote a late reply. If the choice
  is lost after recovery, stay on the host. Honor revocation immediately.
  Follow the requested environment and delivery scope, including clearly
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
