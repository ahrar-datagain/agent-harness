# The evidence ladder, in depth

A claim is as strong as the highest rung it was read on. Rungs are listed lowest first.

## Rung 0: memory, summaries, notes, estimates
- These tell you where to look. They are never the answer.
- Agents in the source study stated, from memory:
  - a time an hour ahead of the clock;
  - a writer count of eleven when there were nine;
  - "that feature has not shipped" when it had shipped two days earlier;
  - a figure "60+" when it was 46.
- **Rule:** before a time, count, id, path, port or status leaves your hands, read it: the clock, the file, the live list, the query.

## Rung 1: reading code or config
- Good for forming a hypothesis, and for finding every place a rule must hold (search, then list every hit).
- It tells you what the author meant, not what runs. Stubs, docs and autocomplete describe every backend a library supports, not the one you run, in the mode you run it.

## Rung 2: a run on a fixture, mock, default config or scratch environment
- Calibration. It proves the check works, not that production works.
- Fixtures have hidden the shape of production: one archive file per row at real interleaving, a config that differs from the real one, a launch that took 20 seconds only with the real plugins installed.
- **Rule:** before a change that touches stored data or launch configuration goes live, measure it on the real shape: a read-only census, a page-for-page copy, or the real config read through its API.

## Rung 3: a run on the real engine, in the real mode, on real-shaped data
- Pin four things: backend, version, mode (headless/headful, pooled/direct, tier) and venue.
- Prefer real data: a restored nightly backup beats made-up rows.
- A run as the application's own restricted role differs from a run as an administrator. One costly query read 1,795 pages as admin and about 16,000 per row under the row-security rules.

## Rung 4: the live system, read now
- **Every replica.** One pod's clean logs said nothing about the other pod.
- **The minute series, not the alert state.** An alert "resolved" during a one-minute dip while the pressure never eased.
- **Active alerts before acting.** A connector was restarted without reading the alarms that had fired for days about that exact fault.
- **The clock.** Read it with a command; never type a time.

## Rung 5: the real product as each role
- Walk the journey before the change, to see what is there and what should be, and again after it.
- Use real-shaped data. Work every number out by hand from the source document, and compare it with the screen. Read it again after each action.
- Sign in as each role that touches the screen, including another client, to check who sees what.
- Evidence must show the behaviour. A video of static screens proves nothing about an upload.

## Across all rungs

### A check that has never gone red is not a check
False greens seen in practice, each caught only by something real being read:

| What happened | How to catch it |
|---|---|
| A merge tool read empty input and reported zero conflicts | Feed it a known conflict first |
| A patch tool printed "Skipped patch" for every path and exited 0 | Check what was applied, not the exit code |
| A suite list missed new checks, so a gate passed without running them | Count the checks that ran against the checks that exist |
| Mutants were "killed" by checks that were failing anyway | Confirm the check is green on the clean tree first |
| A timeout was counted as a pass | Treat a timeout as UNKNOWN, never green |
| A design check needed git; the exported copy had none, so it never ran | Plant a defect that it must flag |
| A setting "never took effect and nothing reported it" (it applied only at creation) | Change the value and show the behaviour change |
| A git boundary found the parent repository and silently skipped every file | Run it on a planted file inside the boundary |

### Absence is not proof
"No slow-query line in the logs" meant only that the logging threshold had not been set, yet the cause was one
query reading 88 million pages. Before you rely on an absence, show that the thing would have been recorded.

### The second model, blind
- Give the reviewer every fact: the diff, the logs, the probes, the earlier findings.
- Give your conclusion only as a claim to attack, and ask for CONFIRMED, REFUTED or UNPROVEN.
- In the source study, about 9 in 10 "complete and safe" claims that a lead put to blind review came back REFUTED.
- When you and the reviewer disagree, a measurement of the deployed system settles it, not the more confident voice.

### Primary sources, searched without bias
- Vendor docs at today's date, the installed binary, the actual error text.
- When the human (or you) suspects a misreading, re-read the cited section before defending the earlier answer.
- Search broadly ("best X, <month year>") before you compare named candidates. A seeded query returns the seed.
