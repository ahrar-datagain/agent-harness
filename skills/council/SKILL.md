---
name: "council"
description: "Use only when the user says 'council' to request three independent reviews from different AI providers."
---

# Council

Each round costs three reviews. Use it only on request, especially for
payments, isolation between clients, schema or data changes, sign-in,
security and releases.

## Prepare

Answer open pull request comments, fix known issues and run the relevant
checks. Give reviewers the updated work. Skip fixes to code the user wants
to discard while exploring alternatives.

Choose one strong model from each of three different providers, all at high
reasoning effort. Use members named by the user or project. Otherwise choose
each provider's latest flagship. If a member is unavailable or fewer than
three providers are available, report the gap before proceeding. Never
substitute silently or count two models from one provider as two votes.

## Brief and launch

Give each delegate a read-only brief with the request, the diff or files and
how to check the facts. Leave out your diagnosis and put any suspicion
forward as a claim to test, asking for CONFIRMED, REFUTED or UNPROVEN with
evidence.

For code reviews, ask each delegate for a score out of 10. Ask them to flag
redundant or low-value tests. When the author shows verification for a
narrow fix, UI polish or an unusual edge case, reviewers should not deduct
points solely for a missing permanent test.

Keep secrets and private names out of delegate tasks and pull request text.
Run the repository's leak check on both before sending them.

Start one independent review per member in parallel. In T3 Code, follow the
[T3 Code instructions](references/hosts/t3-code.md). Elsewhere, use the
agent's own subagent tools.

## Check and repeat

Use `centaur` to check findings against the code as they arrive. Decide what
to fix while the others work. Leave the checkout untouched while any delegate
is reviewing it. If the user marks a review as nonblocking, move on without
waiting and treat a late result as feedback only. Omit its score.

Fix confirmed issues within scope. Never add tests or extract helpers just
to satisfy optional remarks or raise a score.

After fixes, return to the same delegates in the same threads with only the
fix diff and earlier findings. Where the host requires fresh review tasks,
use the same members and pass them that update.

Each full pass counts as one round. Stop when reviewers are satisfied or
after three rounds. If disagreement remains after round three, show the user
both views and let them decide.

## Report

Summarize findings, disagreements and next steps. For code reviews, include
a **Council review** section with the round count and a table with one row
per delegate and one column per round. Write `no score` for a missing score.

When authorized to edit the pull request, update the description before its
closing model and harness line, or append the section if that line is absent.
Do not post a comment. Without a pull request or permission to edit it,
put the results in the final reply only.

Adapted from the tstack `council` skill under the [MIT license](LICENSE).
