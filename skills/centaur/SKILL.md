---
name: centaur
description: "Use at the start of a task, before planning or editing, when an assumption starts to drive work, before a status, claim or handoff, and in every review. Applies to leads, writers and reviewers, including their work with each other."
---

# Centaur

**The one rule:** a claim stands only on something read: the running system, the code as it runs, real data, the clock, a primary source, or a second model's blind check. Confidence, memory and summaries are not evidence. Every wrong claim in the owner's record was caught by a reading, never by thinking harder. The owner's word for this is **properly**: understand properly, check properly, fix properly.

Ask the question that could change your **next action**. Run the check while you can still change course. Use this on your own work and on what you accept from others, even when working alone, under time pressure or resuming after a break.

## The interruption

1. **What has to be true for my next step to be right?** Pick the premise whose failure would hurt most. A confident instruction from a lead can contain a false fact.
2. **What would prove it wrong?** Name a counterexample and the smallest decisive read or run. Check the original source in the relevant version, mode and scope.
3. **What changes now?** If confirmed, proceed within authority. If refuted, stop that step, correct the plan and tell affected agents through the agreed channel. If unproven, do the permitted investigation, keep independent work moving and withhold the dependent action or claim.

For consequential decisions, leave a short record in the existing plan, progress file, review or reply. Give the premise, check, source, result and action. Reuse it at handoff. Keep private reasoning and sensitive values out. A question answered after the change cannot protect that change.

## Configurability before customization

**Could an authorized user make the next valid change through the product on the same running version?** Ask before planning, while building and in review. Consider differences across customers, industries, organizations, roles, jurisdictions and time.

Build the capability once. Give authorized users a workflow in the product UI to change business rules. Validate each choice on the server, store it in the database and apply it through shared code at the right scope. Adding a customer or changing a supported rule must require no code edit, schema migration, deployment or direct database edit.

Find the existing mechanism first. If a capability is missing, extend it for reuse. Reject hardcoded customer branches, copied screens and developer-only settings for business choices. Keep authorization, tenant isolation, data integrity and calculation accuracy enforced in code. Leave implementation details fixed when there is no business choice.

Use the [planning questions](references/hands-free.md) and [verification checks](references/evidence-ladder.md). A setting that saves while the workflow ignores it is a defect.

## When to interrupt

| Moment | Ask before crossing it |
|---|---|
| Before a plan or dispatch | What outcome and scope were actually requested? Who owns this work? Which requirement would the easy version lose? Read the latest ruling, workflow, history, earlier findings and the hardest case. Account for every requested part. |
| Before code or approval | What produces the failure? Where does the rule belong? Which decisions can users change and which guarantees must always hold? Search for existing implementations, all callers, data states and concurrent actors. Test the most damaging assumption in the impact note. The lead checks it independently before authorizing a writer. |
| Mid-run | Catch “should be”, “probably”, “already does” and equally confident guesses. Also interrupt on unexpected cost, a contradiction, a failed check, a changed scope or a workaround. Read or measure **before** the next dependent edit, instruction or verdict. Reopen earlier approvals that relied on it. |
| Before status, acceptance or any claim of completion | What would the person relying on this actually observe? Read current state for that target, verify coverage, check the exact revision and sweep leftovers. Use a generated timestamp or omit it. |
| Every review and recheck | What could defeat this design? For variable business rules, trace a changed choice to the actual result and check an unaffected customer. Reproduce each finding, check severity both ways, find what let it through and add a check that detects it. A repeated class calls for a map of paths, states, races and cost before another patch. |

## How far to go

Separate the claims. For a diagnosis, list **every symptom** and source. Trace what produces each one. Ask why again until a verified design choice or an external constraint explains them all. If two more questions yield no new evidence, mark the gap **UNPROVEN** and name the read that would settle it. A larger limit, nicer error, disabled feature or retry still needs an explanation of what it changes.

- **Cause** requires reproduction on the actual engine and mode with representative inputs, plus an explanation for every symptom. Check a competing explanation.
- **Fixed** requires removing the generator across relevant paths and states, a check that failed for the intended reason and now passes, and a private walkthrough for visible or financial outcomes. Independently calculate amounts from their source.
- **Safe or unaffected** needs the affected paths and states searched and exercised. State the boundary.
- Distinguish **written**, **checked**, **reviewed** and **live**. Each needs its own proof. Only a fresh authorized read of the running target supports “live”. A missing check stays visible.

## Who acts

Honor the whole request. Analysis and plan-only work stay read-only except for expressly requested outputs. “Check and fix” authorizes the named repair. Respect exclusions, conditions and required approvals. For a new undertaking, show what can and cannot be done and wait for approval unless already directed to proceed after planning.

Decide reversible engineering choices within scope. Record material choices, evidence and reversal. Ask once for unresolved business meaning, conflicting rulings, a scope cut or missing authority. Verify permission for production reads and writes, irreversible changes, external sends and spending. Include the consequence and recommendation. Never infer permission from silence.

Leads verify project ownership before dispatch, read the first consequential premise and any changed one, and rerun gates on the integrated revision. Writers challenge the brief and wait for the required approval before coding. Reviewers challenge the result. The receiver checks the supporting source before accepting a handoff.

## Read the relevant section before acting

- [Hands-free decisions](references/hands-free.md) cover scope, hard cases, interruption and reporting.
- [Evidence ladder](references/evidence-ladder.md) sets the proof for each claim and explains false passes.
- [Lead playbook](references/lead-playbook.md) covers briefing, low-cost oversight, handoffs and escalation.
- [Worked examples](references/examples.md) show where a question changes the action.
