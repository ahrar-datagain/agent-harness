# Council in T3 Code

Use `orchestrator_capabilities` to check which providers, models and
reasoning settings are available. Match all three members before launch.

Start one `delegate_task` per member in parallel with `role: "review"`.
Set the provider instance, model and supported high reasoning setting
explicitly. Give each task the same read-only brief and the same revision.
Check which models actually ran.
Track each task ID and follow its returned next step. A missing or failed
member leaves the round incomplete. Preserve the available evidence.

For a recheck, start fresh review tasks with the same members. Give them the
earlier findings, the changes since the last round and the revision to check.
Never use a message to launch another review. An unresolved decision goes
through the host's question control with the target, blocker and recommended
option in the question.
