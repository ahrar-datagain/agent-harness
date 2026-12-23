# Plan the walk

For a recording read the next section and stop there. For a change to how
people complete a task start at [Choose a journey](#choose-a-journey).

## For a recording

Confirm the intended outcome, starting state, data variants, role sequence
and actual target build. Read the project's chosen host, environments, role
grants, sample variants, time zone, destination and delivery conventions.
Preserve the active build and data scope in the private notes. Verify
switches of account, customer, sub-account and role on screen. An
administrator imitating a processor does not establish coverage of the
processor's actual permissions.

For example, a core walk might span an administrator, internal manager,
client administrator, proofreader and processor. Follow the actual sequence
in the product. Include distinct business cases, such as a bill with
multiple entries, a notice with a deadline and an item with no match.
A separate export walk can cover configuration, selection, a held row,
the job, the downloaded file and the next person's view. Use representative
inputs and independently reconcile totals and dates with the source.

## Choose a journey

1. Read the current product rules, design system, permissions, open findings
   and recent decisions. Choose one task with a clear starting state, the
   least privileged participant and the next person who depends on the result.
   Record whether the need is observed, owner-confirmed, inferred or unverified.
2. Walk the current version. Note the first place the person has to guess,
   remember information from another screen, repeat work or doubt completion.
   Separate the effort of acting from the wait for the service. Preserve failed
   attempts. To compare effort later, [measure this version](measure.md)
   before you change it.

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

## Write the plan down

Use [the queue example](example/plan.json) as a starting point. Keep the task
neutral so an evaluator gets no instructions about controls. Separate plans
for different goals. Use cases within a plan for role, device, scope, data
shape, interruption and timing variations. Record the expected disposition
of every item. The external fixture holds the exact member identities.

If the Harness CLI is available, validate it with `harness ux plan --plan PLAN`.
Where required, add `--bind --root ROOT` from the editing session.
