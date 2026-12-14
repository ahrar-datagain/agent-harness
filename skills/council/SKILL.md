---
name: "council"
description: "Use only when the user explicitly requests a council, such as 'run council on this diff'. Skip ordinary reviews, quoted requests and questions about the skill."
---

# Council

Get independent reviews from three providers. Each round costs three
reviews. Reserve it for an explicit council request, often on payments,
client isolation, permissions, schema changes or releases. Ignore mentions
in examples, exclusions and past discussions.

## Before launch

Identify the question, target and stopping point. Clarify an ambiguous
target before spending quota. “Council on this diff” means review and
report. Repairs, publishing, replying, pushing and merging each require
corresponding authority. Another skill cannot expand it.

Inspect open comments, known issues and relevant checks. Answer comments
and fix known problems first where authorized. For a read-only review or
work the user might discard, leave the original intact and note open issues.

## Brief and launch

Choose one strong model from each of three different providers at high
reasoning effort. Honor project restrictions and named members. Otherwise
use each provider's latest eligible flagship. If a member or capability
is unavailable, stop before launch and report the gap. Never substitute
silently or count two models from one provider as independent votes.

Give each member the same read-only brief, target revision and verification
steps. Leave out your diagnosis and the other votes. Ask for **CONFIRMED**,
**REFUTED** or **UNPROVEN** with evidence for each concern. Prohibit nested
reviews. Ask where a demonstrated defect could have been caught.
For code, request a score out of 10 and flag redundant tests.
For verified narrow fixes, UI polish or unusual edge cases, a missing
optional test alone need not lower the score. Preserve required tests.

For an explicitly requested architecture council, share the same workload
and limits with each reviewer. Use `scale-architect` where available to
challenge the first bottleneck, cache boundaries and recovery costs.

Keep secrets and private names out of briefs and pull request text. Run
the repository's leak check on both before sending. Start the three reviews
in parallel using the [T3 Code instructions](references/hosts/t3-code.md)
or the host's own delegation tools.

## Resolve findings

Use `centaur` to verify findings as they arrive. If unavailable, disclose
the gap and check the evidence directly. Track accepted, disputed and
unverified claims with reasons. Never edit a checkout while a member is
reviewing it. For a user-designated nonblocking review, continue independent
work. Treat late feedback as advisory and omit its score.

After the independent pass, group duplicate findings by cause and check
the prior review record. For repeat findings use the
[recurrence guide](references/recurrence.md). Show the missed check and
how to catch the case next time. Leave the history unknown if unproven.

For review alone, report and stop. For authorized repairs, make the smallest
complete fix and repeat the failing check. Decline unrelated suggestions.
Never add helpers or tests just to lift a score.

Count a full pass as one round. After material fixes, send the same
members only the fix diff, earlier findings and new revision.
Reuse threads where supported. Follow the
host's fresh-task rule where required. Stop when satisfied, when only
optional suggestions remain or after three rounds total.

## Report

Give the verdict, revision, evidence, remaining risks and next step. Show
both sides of material disagreements. Identify missing responses and any
fixes awaiting review. Never infer agreement from silence. For code, include
**Council review**, the round count and a table with one row per member
and one column per round. Write `no score` when absent.

Only when authorized, update the pull request description before its closing
model and harness line, or append the section. Otherwise include results
in the reply. Never post the table as a comment.

Adapted from the tstack `council` skill under the [MIT license](LICENSE).
