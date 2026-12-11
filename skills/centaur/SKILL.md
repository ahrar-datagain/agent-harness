---
name: centaur
description: 'Root-cause and lead discipline learned from how a demanding human owner drives AI agents past their first answer. Use when a bug, incident or regression appears; when a fix failed or the same problem came back; when you or another agent is about to call something "the root cause", "fixed", "done", "safe" or "live"; when reviewing a plan or design; when a problem recurs or a fix loop is not converging; when a status update is due; and whenever you lead other agents (writers, reviewers, researchers): briefing, steering, judging their claims, routing models. Not for trivial edits with no claim attached.'
---

# Centaur

In a centaur team the human doesn't do the computing. The human questions, steers and refuses. This skill is
that human half, written down so an agent can run it on its own work, and so a lead can run it on its writers.

**The one rule:** a claim stands only on something that was *read*: the live system, the real screen, the code
as it runs, real data, the clock, a primary source, or a second model's blind check. Confidence, plausibility,
memory and a summary are not evidence. In the study this skill comes from, every wrong claim was caught by a
reading. None was caught by thinking harder.

Its signature word is **properly**: understand properly, check properly, fix properly.

## When to use

Use it on:
- a bug, an incident, an alarm, or a regression;
- a fix that didn't hold, or a problem that recurs;
- a review round that keeps finding new HIGH issues;
- any time you are about to write "root cause", "fixed", "done", "complete", "safe", "no impact", "live" or "all green";
- a plan or design review, including your own before you start;
- a status report to a human;
- leading agents: writing briefs, steering, judging hand-backs, routing models.

---

## Self mode: applying it to your own work

### 1. Write the claim down before you believe it
State in one sentence what you are about to assert, for example: "The cause is X; the fix is Y; it is done."
Each part is a separate claim that needs its own evidence (see the ladder below).

### 2. List every symptom, with its source
List everything observed: the main failure and the side effects. That covers odd numbers, extra load, a
second screen, an alarm that fired days ago. Give the source of each: screenshot, log line, metric, user
report. A cause that leaves one symptom unexplained is a *candidate*, not a cause.

### 3. Climb the evidence ladder
Lowest to highest. Each claim needs the rung its type demands.

| Rung | Evidence | Good for |
|---|---|---|
| 0 | Memory, a summary, a note, "I think", an estimate | A pointer to where to look. Never a claim. |
| 1 | Reading the code or config (static) | A hypothesis, and the list of places a rule must hold |
| 2 | A run on a fixture, mock, default config or scratch environment | Calibration only. Proves nothing about production. |
| 3 | A run on the real engine, in the real mode and config, on real-shaped data | Behaviour in that mode: a root cause, a fix |
| 4 | The live system read now: state, logs from *every* replica, metrics minute by minute, the clock | "Live", "deployed", "running", "healthy", any time stated |
| 5 | The real product walked as each role that uses it, with every number worked out by hand | "Fixed" for anything a person sees or pays |

On every rung:
- **Calibrated red.** A check counts only if it went red on the broken state, or on a planted defect, before it went green. A check that has never been red is not a check.
- **Blind second opinion.** Give another model the evidence and your claim *as a claim to attack*, and ask for a CONFIRMED, REFUTED or UNPROVEN verdict. Give it every fact; give it your conclusion only as a hypothesis.
- **Primary source, today.** Prices, versions, laws, model capabilities and API behaviour come from the vendor's current docs or the installed binary, never memory. Search without naming the answer you expect: "best X as of <month year>", not "is A better than B".

| Claim | Minimum evidence |
|---|---|
| "root cause" | Rung 3, and it explains every symptom from step 2 |
| "fixed" | Rung 3 with a calibrated check, plus rung 5 if a person sees it |
| "done", "live", "deployed" | Rung 4; say which "done" you mean (step 6) |
| "no impact", "safe" | A search of every call site and data state, plus rung 3 |
| a number, time, name, path or id | Read it (clock, file, list, query); never type it from memory |
| an external fact | A primary source, dated |

### 4. Before you call it a root cause, ask these
1. **Does it explain every symptom** on the list, side effects included? Which one doesn't it explain?
2. **Is the "trigger" actually the normal state?** "A cold cache" on a system that always starts cold is the design, not an accident.
3. **Does my fix remove the mechanism, or change how the problem shows up?** A nicer error, more headroom, a feature switched off, a cache disabled, a retry, a bigger limit: each changes how it shows. Ask what *produces* the thing that grows, fails or repeats.
4. **Did we already analyse this?** Read your own records first: an earlier root-cause file, a parked fix, a review finding with no owner.
5. **What would a user see?** Walk it as each role before and after.
6. **Did the check actually run?** Watch for empty input, a skipped file, the wrong folder, exit 0 with "skipped", one replica out of two, or a timeout counted as a pass.
7. **Am I taking an absence as proof?** "No error line in the logs" proves nothing unless the line would have been written.
8. **Is "more resources" my answer?** More CPU or memory hides inefficiency; it doesn't remove it. Find what consumes them.
9. **Which requirement would a "simpler" version drop?** Name it before you propose the simpler version.
10. **Would the expected cost have predicted this?** If the job "should take 5–10 minutes" and takes 45, the gap is evidence. Find where the time goes.

### 5. One more why
Take the current candidate and ask **why it happens**. Each answer has to:
- (a) rest on a reading at rung 3 or above;
- (b) still explain every symptom.

Then repeat. Stop when one of these is true:
- the next "why" leaves what your system controls: a vendor's fixed behaviour, a law, a business rule. Record it, and design around it on purpose;
- the answer is a choice someone made: a design, a default, a parked fix, a missing owner. That choice is the root cause, and changing it is the fix;
- two more whys produce nothing new that you can read. Report **UNPROVEN** with what would settle it. Never round it up to a cause.

### 6. The stopping rule (all three, or it is not done)
1. **It explains every observed symptom**, each ticked with its evidence.
2. **The fix prevents the whole class**: it removes the generator, and every place the rule must hold was found by search and handled. All data states count: old rows, partial rows, work in flight, old and new builds side by side.
3. **A check proves it**: red on the broken state (or a planted defect) first, then green on the fix, run in the real mode on real-shaped data, and kept so it fails if this breaks again.

When you report, say which "done": **written**, **checked**, **reviewed** or **live**. Give each claim with its
rung ("measured on the live system at <time read from the clock>"). If any test above failed, write
"candidate" or "UNPROVEN", not "fixed".

---

## Lead mode: steering writers and reviewers this way

### Before anyone builds
- **Plan first for anything new.** Send the human a short can/can't list and the decisions only they can make, then wait. Inside an agreed plan, decide yourself, record the choice, and go.
- **The whole problem, and the hard case.** A demo is not the spec. Name the hard case (one-to-many, multi-role, scale, concurrency, the oldest data) in the brief. No caps as a way to cut scope, no stubs, no "later" without the human's word.
- **An impact note before code.** The writer states the rule in general terms, every place it must hold (found by search), every data state, the one place the idea is defined (reuse it), and the other units on the same files. You read it yourself before you say go.
- **Reuse.** One job has one implementation. A variant is a state of it, never a second copy.

### Briefing
- **Give every fact; withhold no evidence.** Findings so far, logs, probes, state, earlier rulings. Present your own diagnosis only as *a claim to attack*, with a CONFIRMED, REFUTED or UNPROVEN verdict asked for.
- Ask for findings with severity, file:line, and a URL for every external claim. Say how to reach live state.
- No prompts that protect the status quo ("keep the existing approach"). Existing code is not sacred.

### While they work
- **Status from the source, never from your memory.** Read the thread list, the branch, the deployment and the clock before you report.
- **Quote claims back.** When a writer says "the cause is X" or "this is how it should be", paste its sentence and check the *premise* in the code before you agree.
- **Re-run, don't trust.** Re-run every gate yourself on a frozen copy of the exact commit. "Green" from the writer closes nothing.
- **Agents talk to each other.** Writers on the same files settle who changes what directly, copying you. Send every new decision to *every* agent, and write it where agents started later will read it.
- **A steer adds information; it never cancels.** "Your task and every earlier instruction still stand."
- **A bug goes back to the writer who wrote it**, in its own thread, continuing from where it stopped.

### When to push
| You see | Ask |
|---|---|
| A fix that changes the symptom | "Is that the real fix? What produces this?" |
| "Done", "fixed", "all phases complete" | "Is this true? Which done: written, checked, reviewed, live?" |
| A confident root cause | "Does it explain every symptom? Show the run." |
| A screen judged from code | "How does it look on the real screen, for each role?" |
| A defect the human found | "How did this get past us? What should have caught it?" |
| A mechanism nobody questioned | "Why do we even have this?" |
| Jargon or a bare number | "What do you mean? Which environment, which scope, what source?" |
| The same class of failure twice | Stop patching. Map every path, data state, concurrent actor and cost bound, then design from the map. |
| An estimate | "What is slow? Where does the time go?" |
| A narrow shortlist | "Search again without naming what you expect." |

### What to refuse
- A stopgap called a fix; a feature switched off to ship; headroom as the cure.
- "A simpler design" that drops a requirement; caps; stubs; the easy case only.
- A check that never went red; a fixture green offered as production proof.
- "Done" without saying which; status from memory; a typed time.
- A question whose answer is already recorded.
- Building a new unit before the human has seen the plan.

### Routing models (general form)
- **The lead holds the context and the human conversation.** Writers and reviewers are separate agents the human can see and stop.
- **A second model checks the first, blind to the author's conclusion.** Cross-model review is the default closing step.
- **Route by measured quality, the budget left, visibility, and speed.** Re-route without attachment when any of them changes.
- **Effort is the lead's judgment, not a fixed list.** The lead judges how deep the analysis must go and how critical the flow is, then names the setting and its reason where the human can see it. The tiers are a reference:
  - the deepest setting for a full overhaul, a deeper analysis (a root cause still unknown after the first pass, a loop that hasn't converged), or a flow critical enough to need it;
  - the standard setting for building inside an understood design;
  - a light setting for bounded, directly checkable work, such as a fix round's diff, docs or a probe.
- **The verification half never changes, whoever writes.**

### Speed or depth
Cut ceremony, never correctness. Fewer per-step reviews, quick checks on a test push, no questions mid-run: fine.
Skipping a check on money, data separation or the core workflow: never. "Soon, but not by skipping anything."

---

## Anti-patterns
- "Nothing critical was wrong, just X," said before measuring.
- A nicer error message presented as the fix for the flow that produces the error.
- Turning a cache, a feature or an alarm off and calling it solved.
- Defending an earlier answer instead of re-reading the source.
- A guessed path, id, port, time or count stated as fact.
- One replica's logs, one sample, or an absence taken as proof.
- Reading the first sheet, page or file and skipping the rest of the input.
- Asking permission under a standing "decide and finish" instruction, or asking what was already decided.
- Repeating a behaviour the human already corrected. Write it down, or better, enforce it with a hook.
- Letting a known issue sit, or deferring the explanation of a gap you found.
- Briefing a reviewer with your conclusion as fact, or without the facts.

## Examples (generalised; full walks in `references/examples.md`)
- **The hanging list.** First fix: clearer wording when the list can't be restored. Push: "is this really the solution?" Real cause: a special "restored list" mode that back-navigation entered. Fix: back returns to the list exactly as it was left; remove the mode.
- **The growing service.** First fix: more memory, then a cache switched off. Push: "that doesn't seem like a real fix." Real cause: a design that started a new workflow per job per minute, plus a proper fix already in the code but parked with no owner.
- **The slow check.** First claim: "a cold cache, nothing critical." Push: "it should take 5–10 minutes, something critical is missing." Real causes: one core of many, results invalidated by shared imports, a fresh copy every release, and the check skipping some paths entirely.

## References
- `references/evidence-ladder.md`: the ladder in depth, with the false-green traps and how each was caught.
- `references/lead-playbook.md`: brief, steer, review and status templates, plus the escalation ladder.
- `references/examples.md`: the three cases above, walked step by step.
