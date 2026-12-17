# Choose a journey

Start from an actual complaint, an observation or a decision. Record concrete
evidence separately from a hypothesis. A role title alone does not establish
access, subject knowledge or the frequency of a task.

| Ask | Record privately |
| --- | --- |
| Who does this and how often? | Responsibilities, effective permissions, device, language, experience and time pressure. |
| What just happened? | Entry point, selection, prior task, available evidence and the question in the person's mind. |
| What would go wrong? | Cost of a mistake, missing information, irreversible effects, mistaken success and competing work. |
| What is the next person's task? | Exact records, saved changes, access, history and how to resume. |
| What changes between customers? | Existing settings, who edits them, when they take effect and how to verify another scope is unchanged. |
| What do we know? | Observations, owner decisions, inferred behavior, open questions and a way to disprove each inference. |

Use [the queue example](example/plan.json) as a starting point. Keep the task
neutral so an evaluator gets no instructions about controls. Separate plans
for different goals. Use cases within a plan for role, device, scope, data
shape, interruption and timing variations. Record the expected disposition
of every item. The external fixture holds the exact member identities.

## Choose a baseline

Use the same starting data, policy, account permissions, build conditions,
device, viewport, connection and cache state on both revisions. Put a stable
opaque identifier for these conditions in the fixture and runtime fields.
Test cold starts and repeat visits separately. Preserve every attempt, including
the ones that reached the wrong record or looked complete too early.

Use limits agreed for this job. An extra confirmation before an irreversible
action can be valuable. A repeated confirmation for the same choice rarely is.
Measure whether an operator can make the decision without looking elsewhere.
If no valid earlier observation exists, use a plan with no baseline and no
relative thresholds. Report absolute observations only.

## Migrate by interaction

1. Find the existing component, alternate implementations and current owners.
   `harness ux inventory --patterns PATTERNS --root ROOT` gives counts. Add
   `--paths` only in a private review. See the [example catalog](example/patterns.json).
2. Distinguish an approved pattern from a justified special case, a legacy
   surface to improve and a deprecated choice to avoid in new work. Confirm
   in the rendered experience. Never replace every table on a text match.
3. Start with the shared interaction and one complete journey. Recheck
   neighboring consumers, including the busiest and the least privileged.
   Preserve old links, navigation, focus and saved preferences.
4. Record outstanding consumers and the deciding evidence in the project's
   existing issue tracker. Keep unrelated work out of urgent fixes.
