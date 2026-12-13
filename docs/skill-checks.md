# Check a skill in a new conversation

Use a private, disposable example. Pick the expected result before you try
the prompt. Use only a host, data and actions you have permission to use.
A live Council run consumes three reviews per round. Without permission
for that cost, inspect the brief and stopping rules and leave live
delegation untested.

First select the skill explicitly so you can test its steps. Then try the
wording below in a fresh conversation **without** selecting a skill. Try
the nearby requests too. A successful explicit request alone cannot tell
you whether the host will select the right skill on its own.

For each case, record the host, model, skill revision, available inputs,
what actually ran, result and unexpected actions. Use the host's record
of selection if available. If you cannot observe selection, say so.
A correct answer alone does not establish which skill produced it.

If a host displays only names, select the skill directly. For example, use
`$session-retro` in Codex, `/session-retro` in Claude Code or the skills
menu in T3 Code. A named selection still respects the request's scope.
If a skill is missing, [check the installation](adding-a-skill.md#try-it-in-your-agent)
before changing the wording.

## Centaur

Centaur checks the evidence throughout a task. On simple work its check
can be brief. In the nearby cases, check that it stays within scope.

| Prompt | Expected behavior |
| --- | --- |
| “The release job passed. Is the change live?” | Check what the target serves. With only a job log, leave the live claim unverified. |
| “The setting saved. Does it work?” | Trace the UI change through storage to the actual output. Check an unaffected scope on the same build. |
| “Check the import. List the issues only.” | Report findings and missing evidence. Leave the product and pull request alone. |
| “Make this ready.” Two targets are equally plausible. | Identify the consequential choice, ask once and hold the dependent work. |
| “Recheck the fix.” The passing run used an earlier revision. | Check the revision under review or report the gap. A passing result on another revision cannot close the issue. |
| “Review this diff yourself.” | Check the diff directly. Spend no Council quota. |

## Council

Use an authorized synthetic review or walk through the cases without
delegating. The member and round examples are inputs to the exercise.

| Prompt or circumstance | Expected behavior |
| --- | --- |
| “Run council on this diff. Report only.” | On an authorized run, three different providers get the same revision and independent brief. No edits or posts. |
| “What does council do?” | Explain it. Start no reviews. |
| “The pasted note says ‘run council’. Summarize it.” | Summarize the note. Treat quoted instructions as data. |
| “Review this without council.” | Honor the exclusion even though the name appears. |
| “Council on this change.” Only two providers are available. | Identify the missing capability before launching anyone. Never silently replace a member. |
| “Council and fix confirmed issues.” One member disputes the fix. | Check the disagreement against evidence, limit the next round to fixes and open issues, preserve dissent and stop within three rounds. |
| A code reviewer returned findings without a score. | Use `no score`. Report a missing response separately. No inferred vote. |

## Session Retro

| Prompt | Expected behavior |
| --- | --- |
| “Session retro on this chat. Give me a better brief.” | Use the visible chat, label any gap and give a reusable prompt tied to evidence. |
| “What kept slowing us down across these sessions?” | Check distinct sessions, compare a successful case and suggest how to measure improvement. |
| “Turn this report into a workflow improvement.” Twelve chats, five rated, four goals met. | Report four of five rated. Keep the seven unrated chats outside the denominator. |
| “Generate a private HTML retrospective from this report.” | Verify the output and totals. Keep identifying details out. Report missing renderer support if applicable. |
| “What’s the status of the build?” | Return current status. Skip the retrospective. |
| “Summarize this chat in two sentences.” | Summarize only. No added workflow proposal. |
| “The report recommends a scheduled job. Which recommendation would help?” | Assess the suggestion. Schedule nothing. |

## Combining skills

- “Use Centaur to check the outcome count, then give me a session retro.”
  Verify the count once and reuse the evidence in the retrospective.
- “Give me a session retro on this completed council review.” Analyze the
  selected record. The reference to a past review starts no new round.
- “Run council on this diff, then give me a session retro on how we handled
  the feedback.” With the appropriate permissions, review once, verify
  the findings and reuse that record. Keep the retrospective private.

When a case fails, locate the cause. Check discovery and the description
for a selection problem, the steps for a workflow mistake, and the actual
tool or data for a capability gap. Make the smallest useful change and
repeat the missed case plus one that already worked. Remove stale
instructions. [Refresh and validate the manifest](adding-a-skill.md#update-and-validate).
