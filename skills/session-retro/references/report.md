# Private HTML report

Write the analysis yourself. The [renderer](../scripts/report.py) only
validates counts, aggregates anonymous rows and formats your conclusions.
It needs Python 3.10 or later and the bundled [style sheet](../assets/report.css).
It does not retrieve sessions, call a model or load remote resources.

From the skill folder, run `python3 -I -B scripts/report.py OUTPUT.html`
with a UTF-8 JSON object on standard input. Use a new file in the user's
private output folder outside version control. Avoid saving intermediate
input. The example uses fictional sessions.

```json
{
  "scope": "Two selected chats this week. Both include the review.",
  "summary": "Check the retry path before handing a fix to review.",
  "sessions": [
    {"id": "S1", "goal": "Fix", "outcome": "fully", "friction": ["Late retry check"]},
    {"id": "S2", "goal": "Fix", "outcome": "mostly", "friction": ["Late retry check"]}
  ],
  "stats": {"User messages": 8},
  "keep": ["A failing check reproduced the original issue in S1 and S2."],
  "actions": [{
    "finding": "In S1 and S2 review was the first time anyone retried the action.",
    "change": "Exercise retry before review.",
    "check": "Count comparable fixes that need a second round for retry behavior.",
    "prompt": "Make the first request fail. Retry it and verify that the action runs once."
  }],
  "limits": ["Both chats concerned the same feature. Other work may differ."]
}
```

With a supplied report, replace the entire `sessions` array with an
aggregate object. Here only five of twelve sessions have a rating.

```json
{
  "total": 12,
  "outcomes": {"fully": 3, "mostly": 1, "partial": 0, "missed": 0, "unclear": 1}
}
```

- `scope`, `summary` and `sessions` are required. State the source and gaps.
  Use anonymous, distinct S numbers for rows. Omit an unknown `goal`,
  `friction` or `outcome`. Each friction label counts once per session.
  Use `unclear` if assessed but inconclusive. An omitted rating stays unrated.
- With aggregate data, omit an unknown `total`. Supply `outcomes` only for
  a complete distribution across the five labels above. If only a combined
  rate or selected categories are available, describe them in the text.
  Never reconstruct individual sessions from totals. For measured
  friction and optional comparisons, see [compare reviews](compare.md).
- Optional `stats` maps short labels to counts. Optional `charts` maps
  headings with units to labeled counts, such as
  `{"Tool calls": {"Searches": 7, "Edits": 3}}`. Counts are nonnegative
  integers. Do not mix units in a chart or duplicate a computed chart.
- `keep` and `limits` are optional lists of sentences. Each optional action
  needs a finding, change and check. Add a `prompt` when useful. All values
  are plain text. Review them for private details before sending them to
  the renderer. HTML escaping does not anonymize the input.

Inspect the result, including outcome coverage, chart units and prompt text.
Link the new file locally with a short takeaway. If you cannot create a
file, give the findings in chat and say what prevented HTML output.
