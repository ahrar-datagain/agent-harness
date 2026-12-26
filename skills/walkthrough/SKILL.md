---
name: "walkthrough"
description: "Use for a browser walk, a slow interaction or frontend work that changes how people complete a task: steps, lists, tables, choices, or buttons that are hard to tell apart. Also to record a workflow video, review footage for split-second defects or verify a requested walkthrough upload. Replaces video-walkthrough and workflow-ux. Skip a typo in one label, ordinary checks without a walk, a single screenshot, the harness ui walkthrough command and backend-only edits."
---

# Walkthrough

Start with what a person needs to accomplish. Then plan, build, record,
review or deliver the walk to it. Do only the job that was asked for.

## Choose the job

| Job | Read, in this order | Not needed |
| --- | --- | --- |
| Correct one label or text | Nothing more here. Check the affected label in its actual context. | A plan, a walk, a recording |
| Walk a running screen or investigate a slow interaction | [Time the actions](references/action.md) during the existing walk. | A recording or an upload. Repeat only if a delay remains unexplained and permission covers it. |
| Change how people complete a task | [Plan](references/plan.md), [build](references/build.md), [review as a person](references/review-person.md). [Measure](references/measure.md) before and after if you claim less effort. | A recording, unless requested |
| Record a workflow | [Plan](references/plan.md), first section only. [Browser choice](references/hosts/session.md) before touching any browser. [Record](references/record.md), then [review the frames](references/review-frames.md). | Build, measure |
| Review a supplied recording | [Review the frames](references/review-frames.md) | A browser question, a live site, a rerun |
| Judge a screen or journey | [Review as a person](references/review-person.md). [Measure](references/measure.md) if effort is claimed. | A recording |
| Deliver a finished recording | [Deliver](references/deliver.md) | A second recording |

For a `harness ui walkthrough` receipt stop here and run that command. It
belongs to closing a work item. `harness ux walk` checks a measured run.
Neither needs a recording, a browser question or an upload.

## The whole walk

1. **Plan.** Who does what for which result, the starting state, the least
   privileged participant and the next person who depends on the result.
2. **Build** or change the screens with that in mind.
3. **Record** one full video per workflow as the real role, from the actual
   entry point through decisions, handoffs, waits, saved result, reload and
   next reader.
4. **Review.** Every recording frame by frame for what flashes by, as a
   separate review with timestamps. Every changed task as a person: effort,
   guessing, recovery, keyboard and terms. Check the visible result, reload,
   persisted record, denied action and next role.
5. **Deliver** when requested, for the team or for stakeholders. Keep
   technical analysis separate from team videos.

## Always

- During an authorized live walk, [time each action](references/action.md)
  as you take it where the project permits measurement. Include the first
  visible response, the verified usable result and what occupied the wait
  in your private account of the step. Say when you cannot tell. This adds
  no actions, release conditions or permission to use a site.
- Use project settings and the latest user directions. Keep private values
  outside this skill. Keep personal details and raw evidence private.
- Use the requested QA or production environment and existing grants.
  Carry out actions and delivery explicitly requested or clearly implied
  by the task, subject to current project restrictions. “Show production”
  alone grants no permission to mutate it. Check only a missing decision.
- A mock, a build and a screenshot each answer a different question. Check
  the real task on an approved build. A finished recording is not proof of
  a correct workflow.
- If a host cannot run a required check, report the gap. A reminder or an
  acknowledgement never establishes readiness.
- Always close the contexts, tabs and processes this walk owns. Verify
  shutdown. Preserve shared browsers and the sole unverified original.

## Return the result

Lead with consequential issues. For each, give the timestamp or step, visible
behavior, expected behavior, impact, corroborating evidence and next check.
State what could not be verified.

- **After a change:** what changed, who benefited, what remains untested and
  the largest observed obstacle.
- **After a recording or a review of one:** the workflow, environment and
  build, roles actually covered, data variants, duration, observed capture
  quality, gaps, final outcome, and verified links or precise delivery status.
