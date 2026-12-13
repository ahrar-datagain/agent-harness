# Roles and effort

The lead is the top-level session. A change of model leaves the role unchanged.
Only the lead may push with the owner's authorization. Delegates return the
commit and verification results to the lead. Keep project review rules in force.

When benchmark results inform a role choice, the lead checks current public
results directly on the web at decision time. Match the task, model version,
agent software, effort and metric. Date and link the sources. Say where
evidence is missing or results use different conditions. Keep private details
out of searches. Project model restrictions and independent review still apply.

Run [controlled comparisons](../benchmarks/README.md) with agents or model
quota only when the owner explicitly requests a trial. The lead runs at max
and is never delegated.
For each child, choose a capability class for the role and an effort tier for the work.
Record the tier and the reason in both the child's title and the ticket.
For example: `Trace duplicate payments (max: risk of charging twice)`.

## Effort guide

These tiers are a reference, not a fixed schedule.
The lead judges how deep the analysis must go and how critical the flow is.
A critical flow may justify max even on the first pass.

### High: a result you can check directly

- Review a simple change.
- Re-review a fix round. Check the fixes' diff against the open findings.
- Edit docs, copy or configuration.
- Make a mechanical change, run a probe or look up a fact.

### Xhigh: work within an understood design

- Build a feature, fix a bug or refactor code. This includes core workflows whose rules are known and preserved.
- Review a use-case group as a whole.
- Write an impact note or research a defined question.

### Max: a full overhaul or deeper analysis

Max is not the default for delegated work. Consider it when:

- Redesigning or restructuring a system, or reviewing that overhaul.
- A HIGH finding remains open after review round three. Map the full problem before another fix attempt.
- The first pass has not identified the root cause.

## Business rules

Apply the [shared engineering rule](agents.md) in the brief, the implementation
and the review. For a variable business rule, name who changes it in the
product and which results should change or stay the same on one build.

## Critical and core workflows

Each project names its critical and core workflows. Give each workflow a card that answers four questions:

- What does it do?
- Where does it live?
- Which rules must it preserve?
- Which checks guard those rules?

The tooling for this register is not built yet. Today the lead puts the card in the brief.
Anyone changing or reviewing the workflow reads the card first.
Use the strongest available class for either the writer or the reviewer.

For example, a small fix in a payment flow might need xhigh if the rules are clear.
An overhaul of that flow calls for max. Even a small change may warrant max if it risks charging someone twice.

## Capability classes

- `code-strong` writes features, fixes and refactors. It can use high, xhigh or max.
  Writers usually start at xhigh. Consider max after several review rounds without convergence, or sooner if the risk warrants it.
- `review-max` reviews changes. It can use high, xhigh or max. The class name does not set the effort.
  Assign one reviewer per use-case group, typically about five writers. Give the reviewer the full context.
  The reviewer must use a different model from every writer in the group.
- `research` maps problems, explores designs and answers research questions. It can use xhigh or max.
- `bounded` handles directly checkable tasks such as lookups, probes and copy edits. It uses high.

## Account access

Each developer maps classes to models in local settings. The [model preset](presets/models.toml) is optional.
If the developer's accounts cannot reach a model, skip it and report the gap. Never silently substitute another model.
