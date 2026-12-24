# Behavioral Evals (`evals/`)

Inspired by `t3code/evals/` and 2026 harness engineering: unit tests verify Python code,
while behavioral evals verify that **instructions, skills, and architectural sensors**
actually prevent recurring agent failure modes.

## Structure

- `cases.json` — Versioned scenarios covering shared-checkout safety, Radar collision
  steering, N+1 loop batching, silent exception refusal, configurability over customer
  hardcoding, runtime capability probing, 1-vs-1,000 scale proof, and cold review independence.
- `runner.py` — Deterministic offline calibration runner (verifies every sensor-backed
  eval case catches bad code and passes fixed code with zero LLM spend) plus a rubric
  scorer for evaluating model responses when tuning `AGENTS.md` or `skills/`.

## Running

```sh
# Fast deterministic sensor + rubric calibration (runs in CI / pytest, 0 LLM cost)
uv run python evals/runner.py --calibrate

# Score a saved JSON map of {case_id: model_response_text} against the behavioral rubric
uv run python evals/runner.py --score responses.json
```

## Adding a Case

When a model violates a core rule or skill in real work:
1. Add a minimal failing case to `cases.json` first (with `bad_code` / `good_code` if
   mechanically detectable, plus `must_include` / `must_avoid` rubric signals).
2. Prefer turning the failure into a mechanical sensor in `harness_core/sensors.py`
   rather than adding more prose to `AGENTS.md`.
3. Re-run `uv run python evals/runner.py --calibrate` and confirm pass.
