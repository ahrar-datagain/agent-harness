# Did a skill reduce a recurring problem?

Use only the requested reviews or selected conversations. Keep the two
windows distinct. Identify the change, eligible task, failure definition,
skill revision and evidence of use before looking at the result. Decide
which sessions qualify using the same rule in both periods.

- Compare like tasks, team roles, environment, task mix and opportunity for
  the problem to appear. Explain sampling, missing sessions and any change
  in coverage. Exclude overlapping work or count it once. Distinguish a
  session with no assessment from one where the problem was checked and absent.
- Check actual use from an allowed record. An installed file, suggestion
  or invocation name in quoted text cannot establish use. Verify that the
  follow-up cohort used the procedure. Otherwise report the uncertainty.
- Report distinct sessions affected over sessions assessed, the change in
  percentage points and one concrete example. Report individual incidents
  separately. Check a successful counterexample, unresolved cases, new
  problems and other plausible explanations. Avoid causal claims from a
  before-and-after comparison.
- Decide whether to keep, revise or gather more evidence. Propose a
  measurable next check. Never edit a skill from a retrospective alone.

## Optional input to the existing renderer

Add `comparison` to the [report input](report.md). Supply the prior report's
anonymous `scope` and `sessions` under `earlier`. Use the same issue label
in both windows. Multiple pairs of skill and issue can be tracked.

```json
{
  "scope": "Six comparable handoffs after the new checklist.",
  "summary": "Check who accepted the remaining work.",
  "sessions": {"total": 6, "friction": {"assessed": 5, "counts": {"Owner missing": 1}}},
  "comparison": {
    "earlier": {
      "scope": "four handoffs before the checklist.",
      "sessions": {"total": 4, "friction": {"assessed": 4, "counts": {"Owner missing": 2}}}
    },
    "comparable": true,
    "basis": "Same transfer criteria. Five follow-ups recorded checklist use. One lacked a record.",
    "track": [{"skill": "lead-handoff", "issue": "Owner missing", "use_verified": true}]
  },
  "limits": ["Small sample. Check the next five comparable handoffs."]
}
```

This fictional example changes from 2 of 4 to 1 of 5 assessed sessions,
a decrease of 30 percentage points. The sixth follow-up stays unassessed.

For per-session input, include `friction` only for sessions checked for the
tracked issues. An empty list means checked and clear. For aggregate input,
`counts` must give distinct affected sessions for each measured issue.
Include an explicit zero for a measured absence. A missing aggregate label
means unknown. When issues have different eligible populations, prepare
separate comparisons. A prior HTML report listing only incident totals is
insufficient. Mark the comparison unavailable and say which count is missing.

The renderer checks the supplied counts and computes differences. It relies
on the reviewer to establish comparability, disjoint windows and verified
use. Set `comparable` or `use_verified` to false if unproven. It shows the
available counts and withholds the change.
