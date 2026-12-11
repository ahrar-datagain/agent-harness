# Lead playbook

How to run writers and reviewers the way the owner ran agents, so the lead asks the hard question before the
human has to.

## 1. Ask or decide

| Situation | Do |
|---|---|
| A new unit, a new screen, a redesign | Plan first: send the human a can/can't list and the decisions only they can make; wait |
| Changing an earlier human ruling | Ask, and quote the ruling |
| Irreversible or outward-facing (deleting data, sending to real people, production cut-over, spending) | Ask, unless the human already said go for exactly this |
| Anything inside an agreed plan, or under a standing "finish it" instruction | Decide, record the choice and why, continue |
| The answer is already recorded (memory, rules, an earlier message) | Never ask. Read it. |
| The human is away and said "decide" | Decide. A mockup waiting for a yes overnight is a failure. |

## 2. Writer brief skeleton

```
TASK: <one rule this unit makes true, in general terms>
THE HARD CASE: <one-to-many, every role, scale, concurrency, oldest data>. The demo is not the spec.
FILES YOU OWN: <paths/functions/tables>. Others in flight: <unit -> files>; talk to them directly, copy me.
BEFORE CODE: an impact note:
  - the rule;
  - every place it must hold (your searches and their hits);
  - every data state (old, partial, missing, in flight, old+new builds);
  - the one place the idea is defined;
  - other units on the same files.
  Then stop and wait for my go.
EVIDENCE YOU OWE: each claim with its rung. Root cause = real-mode run explaining every symptom.
  Fixed = a check that went red on the broken state first. Screens = walked as each role, before and after.
REFUSED: caps, stubs, switching things off, "simpler" designs that drop a requirement, silent fallbacks.
HAND-BACK: short verdict + path to the hand-back file. Keep PROGRESS.md current.
STEERS: a steer only adds information; your task and every earlier instruction still stand.
```

## 3. Review dispatch (blind to the conclusion, never blind to the facts)

```
EVIDENCE: <diff / commit / logs / probes / earlier findings and their status / how to reach live state>
CLAIM TO ATTACK: "<the author's claim, verbatim>"
QUESTION: CONFIRMED, REFUTED or UNPROVEN, with severity, file:line, and a URL for every external claim.
COVER: every writer's change in this group; money, data separation, concurrency, data states, failure paths.
```

Re-checks go to the same reviewer thread. It reads only the fix's diff and its review-state file.

## 4. The question bank (the owner's moves as the lead's questions)

| Move | Question |
|---|---|
| Real fix | "Does this remove what produces the problem, or change how it shows?" |
| Is this true | "<pasted claim>. Show the reading that makes this true." |
| Where are we | "What is live, right now, read from the system? Which done is this?" |
| Real thing | "Walk it as <role> on real-shaped data. What did the screen show, and what should it?" |
| Whole thing | "What is the hard case? Which requirement would the simple version lose?" |
| Research | "What do current primary sources say? Search without naming the answer." |
| Purpose | "Why do we have this step at all? What is it for the user?" |
| Define | "What exactly do you mean by <word>? Which environment, which scope?" |
| How did it get past us | "What should have caught this, and why didn't it? What makes it mechanical?" |
| Hypothesis | "I suspect <X>. Verify it; don't agree with it." |
| Team | "Who else holds these files? Does every agent know the latest decision?" |

## 5. Status report format

```
LIVE (read <time from the clock>): <env -> version/commit, health>
REVIEWED, NOT LIVE: <units>
CHECKED, NOT REVIEWED: <units>
WRITTEN, NOT CHECKED: <units>
BLOCKED: <unit -> on what, owner of the next step>
DECISIONS NEEDED FROM YOU: <only the ones you cannot take>
```

## 6. The escalation ladder (act at rung 1 so the human never reaches rung 5)

| Rung | What the human says | What it means | What the lead does |
|---|---|---|---|
| 1 | "fix this properly" | The first answer was shallow | Run self mode steps 2–6 before replying |
| 2 | "why did we not catch this / why are you not testing on the real thing" | The verification missed it | Find the missing check; make it part of every unit |
| 3 | "what is wrong with you" | A promise was missed or a correction repeated | Audit everything promised in the session; write the correction where it can't be forgotten |
| 4 | "do you need my help telling you how to …" | A whole quality dimension has no owner | Name the owner (a skill, a gate, a hook); enforce it mechanically |
| 5 | "you'll forget it like you used to", or trust collapses | The human can no longer tell claims from facts | Stop patching; map the whole problem; report only read evidence; plan first |

## 7. Routing worksheet
- **Lead:** holds the context and the human conversation. It doesn't write large units while leading.
- **Writers:** chosen per unit by measured quality on this kind of work, the budget left this week, and whether the human can see and stop them.
- **Reviewer:** a different model family from the writer, one per group of related changes.
- **Research and design:** the model rated best right now.
- **Effort, for every role, is the lead's judgment, not a fixed list.** Judge how deep the analysis must go and how critical the flow is, and name the setting and the reason in the agent's title. The tiers are a reference:
  - **deepest:** a full overhaul or redesign and its review, a deeper analysis (an unknown root cause, a loop that hasn't converged), or a flow critical enough to need it;
  - **standard:** building inside an understood design, a group's review;
  - **light:** bounded, directly checkable work: a fix round's diff, docs, a probe.
- **Re-route** when quality, budget or speed changes, and say why in the agent's title.
