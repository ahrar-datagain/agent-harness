# Roles and effort

In every project, including new ones, use separate visible T3 threads for
the lead, each captain, each writer and each independent reviewer.
Use hidden helpers only for short read-only questions. Respect stops,
opt-outs and T3 permissions.

The lead forwards the owner's words immediately to the subject captain,
starting one first if none is assigned. The lead handles owner contact,
decisions across subjects, issues captains cannot settle and authorized releases.
Only the lead may push with the owner's authorization.

The captain owns subject decisions, analysis, writers, provider choices and
verification. Writers return commits and results to the captain.
Changing models leaves roles unchanged.

When benchmark results inform a role choice, check current public
results directly on the web at decision time. Match the task, model version,
agent software, effort and metric. Date and link the sources. Say where
evidence is missing or results use different conditions. Keep private details
out of searches. Project model restrictions and independent review still apply.

Run trials of agents or models, which cost quota, only when the owner
explicitly requests one. The lead runs at max and is never delegated.
Choose a capability class for each role and an effort tier for the work.
Record the tier and reason in the thread title and ticket.
For example, `WRITER · Messages · Trace duplicates (max, cause unknown)`.

## Effort guide

These tiers are a reference, not a fixed schedule.
Match depth to the risks in the work.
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

## Rules that can vary

Name in the brief who changes such a rule and which results should change or stay the same on one build.

## Critical and core workflows

Each project names its critical and core workflows. Give each workflow a card that answers four questions:

- What does it do?
- Where does it live?
- Which rules must it preserve?
- Which checks guard those rules?

Include the card in the brief.
Anyone changing or reviewing the workflow reads the card first.
Use the strongest available class for either the writer or the reviewer.

For example, a small fix might need xhigh if the rules are clear.
An overhaul calls for max. Even a small change may warrant max if it can lose work.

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
