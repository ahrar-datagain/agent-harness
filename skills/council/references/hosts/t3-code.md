# Council in T3 Code

Use `orchestrator_capabilities` to check which providers, models and
reasoning settings are available. Match all three members before launch.

Confirm the user requested visible threads and T3 permits all three starts.
If either is missing, report the gap before launching. Start the reviewers
in parallel with `t3_thread_launch`, one visible thread per member. Name
the role, subject and work item in each title. Set `notifyOnCompletion: true`
and specify the provider instance, model and supported high reasoning effort
in `modelSelection`. Give each reviewer the same read-only brief and revision.
Track each thread and run ID, and check which models actually ran. A missing
or failed member leaves the round incomplete. Preserve the available evidence.

For a recheck, keep the same members. Follow the host's rules for reusing
their threads or starting fresh visible ones. Give them the earlier findings,
the changes since the last round and the revision to check.
Never use a message to appoint a new reviewer. An unresolved decision goes
through the host's question control with the target, blocker and recommended
option in the question.
