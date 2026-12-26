# Lead playbook

## Before dispatch

Give investigators the outcome, evidence, known risks, relevant revision and
protected behavior. Ask for the strongest counterexample and what observation
would change the decision. Let the evidence determine whether to remove a
step, repair a component or redesign the workflow. Preserve independent
first assessments before sharing proposed solutions. An informed critique
is useful but cannot count as a second independent assessment.

`harness desk` shows what your agents have handed in or asked. For more use
the `lead-handoff` coordination guide. Share changed facts with affected peers
directly. Keep the lead informed of holds and conflicts. A correction belongs
to its original author. Never present your proposed implementation as an
owner instruction. Confirm the affected work applied the new revision.

On a lead change or interrupted assignment, use `lead-handoff` when
available. A handoff draft or an old worker's notification grants no new
authority. Check the current owner before resuming.

Read the project, designated lead, unit, current release line, live assignments and claims. Check both the sender's authority and the intended destination. A valid thread can still be the wrong project lead. Route work through the owner of the project. Settle overlapping paths, functions, tables, migrations and generated files before editing. Use one shared checkout where required.

The lead keeps the owner conversation. Use writers and reviewers the owner can see and stop. Choose depth by consequence and uncertainty. Use the deepest appropriate effort for an overhaul, a critical risk or a persistent unexplained failure. Use standard effort inside a known design and lighter effort for directly checkable work. Follow the active model policy. Record the choice and reason. Check measured quality, availability, budget, visibility and control. Verify what actually ran. Never silently substitute.

### Brief each writer on one rule

- Give the outcome, boundaries, latest decisions, approved mode, hardest case, workflow and how to find the original evidence. Identify any assumptions explicitly.
- Specify ownership and coordination, permitted checks, test venue, reporting path and who may authorize the next step. Resolve shared work directly with the other unit and copy the lead where permitted.
- Require an impact note **before code**. The writer waits for the lead’s approval to start that change. Include the general rule, search results for every affected path, the one existing definition, system areas, neighbors, data states, races, costs, possible counterexample and intended failing check.
- For a business choice, include two valid configurations, the authorized role, the UI workflow, the database record and the shared code that applies it. Use the [planning questions](hands-free.md) to separate configurable behavior from guarantees the code must enforce.
- Read the note yourself. Open the source that could overturn the design. Compare affected and unaffected roles, ownership boundaries, worst input shapes and cost as unrelated data grows. Record the approval against this scope and revision. Withhold approval if the decisive check is missing.

## Mid-run oversight without replaying conversations

Every agent tests the next consequential assumption immediately. The writer owns the first check. The lead also checks the premise before issuing a consequential steer, accepting a changed design or relying on a handoff. Apply the same rule to the lead's own decisions and a reviewer's verdict.

| Signal | Response |
|---|---|
| Routine progress within the approved design | Keep the progress record current. No extra review or repeated reading. |
| A customer name, fixed business value or copied workflow enters the implementation | Check whether a supported difference has become a code branch. Trace the existing configuration path before accepting the change. |
| First risky boundary, a surprising result, repeated failure, new workflow, new scope, proposed shortcut or disputed fact | Record a checkpoint before crossing the boundary. Include the pending action, factual premise, contrary case, evidence pointer and decision needed. Continue unrelated work. |
| Missing evidence or conflict with an approval | Hold only dependent work. The lead reads the changed checkpoint and decisive source, then confirms, narrows or withdraws the approval. |
| Restart or lost context | Recover the latest scope, decisions, open checks and ownership. Verify version and evidence freshness before resuming. |

Use event notifications and existing handoff points. On a signal, read only the new authorized progress or activity summary and the relevant observation. Follow the source if needed. Avoid polling, whole-history replay and a model call per step. An optional visible summary is a clue. Never request private reasoning or copy thought streams. If there is no activity feed, use the same explicit checkpoint before the risky action. If an alert arrives late, inspect the actual effects and recheck before further use.

Tell affected agents the disproved premise, source and required change. Ordinary steering adds information and preserves earlier instructions. Change a ruling through the authorized decision process. Update the shared record so later agents see it. Return defects to the original writer when possible. Resume stopped work without starting a competing writer.

## Handoffs and reviews

1. **Writer** checks the change as a reviewer would, including failure, concurrency, scale and skipped work. Give a short verdict and a pointer to evidence, decisions and leftovers. State what the lead must still verify.
2. **Receiver** quotes the material claim, checks its premise at the source and rejects unsupported advancement. The lead reads the diff and reruns the required gates on the exact frozen integrated revision. An isolated green cannot close an integrated change.
3. **Lead** groups related changes for independent review under the project's policy. Use one reviewer for the integrated group, with a different model from its writers when required. Give the reviewer every relevant fact, revision, workflow, constraint, evidence location, known gap and prior finding. Present any diagnosis as a claim to challenge. Ask for severity, source, counterexample, scope and verdict. Never ask for agreement.
4. **Reviewer** verifies the actual change and its interactions. Tag each finding by origin — latest fix, earlier miss, older code, another unit or the checks. Anchor it to the reviewed revision. For missing behavior, show where it was required and how the absence was established.
5. **Lead and writer** verify findings in both directions. Fix and check small findings within the round. Recheck the fixes, affected paths and earlier findings. Keep a versioned review record across rounds even if the review session changes. Track unrelated issues with owners. Escalate unresolved material disagreements under project policy.
6. **Before release** reconcile the reviewed revision, actual gate results, private walkthrough, open findings and release authority. Follow the evidence ladder for every outward claim.

For configurable behavior, the **writer** reports the changed and unchanged outcomes on one build. The **reviewer** tries a different valid choice and checks for a hardcoded branch, an ignored override or a change leaking into another scope. The **lead** verifies the [configuration evidence](evidence-ladder.md) before accepting the claim. Use the existing review round.

## Short forms for the existing record

Use only the fields needed at that decision. Keep private details with the authorized source.

- **Brief** — outcome and hard case · scope and exclusions · responsible agents · prior evidence · check before action · approval needed · proof owed
- **Changed premise** — pending action · claim · observation that would overturn it · actual source and result · hold or proceed · affected decisions
- **Review request** — revision and workflows · requirements and constraints · evidence and gaps · claim to challenge · independent verdict with severity and source
- **Handoff** — stage and scope · claims with evidence levels · decisive questions already tested · choices and reversals · leftovers, owner and next step

## Escalate the response, sparingly involve the owner

- **First shallow answer** — ask what generates the symptom and reproduce it.
- **Missed defect** — identify and calibrate the missing check. Assign responsibility.
- **Repeat or missed promise** — audit outstanding commitments. Stop patching that class. Map paths, data states, concurrent actors and cost. Change the process that allowed the repeat.
- **Review loop** — follow the project's stop rule, remap before coding again and preserve all requirements. A split changes sequencing only.
- **Repeated correction despite a written rule** — move the check to the action that creates the error. Prefer generated facts over reminders. Record a scoped proposed rule and regression case. Only the authorized policy owner can adopt a new standing rule.

For a recurring miss, compare one failed request with one that went well.
Find the instruction, missing input or tool behavior that changed the
result. If authorized to revise the skill, replace the misleading step,
replay both cases and keep the simpler wording that works. Personal
preferences belong in the user's instructions. Keep the shared workflow
portable.

Use [hands-free decisions](hands-free.md) to decide what needs the owner's attention. Keep the full record local and send the shortest update that lets the recipient make the next decision.
