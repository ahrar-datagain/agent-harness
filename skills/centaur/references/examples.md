# Worked examples (generalised from real cases; no client data)

Each case gives the facts as they stood when the agent first answered, its first answer, the human's push, the
deeper cause, and how this skill's steps would have gone.

## A. The list that hung after "back"

**Facts at the start.**
- A user opens an item from a filtered list, then goes back.
- The list sometimes hangs with a "Retry" button that never helps.
- The page shows a banner with an internal id and a button to switch filters.

**First answer.** Make the code that writes the list's address and the code that reads it share one naming
rule; let old addresses still open; when an address can't be restored, say so in plain words and offer the
filter button.

**The push.** "Is this really your solution? Do you even understand the UX?"

**Deeper cause.**
- Back-navigation opened the list as a *new page* in a special "restored" mode, with two different back controls.
- The browser's own Back then returned to the item.
- The mode had its own banner and tabs that behaved differently, and one of them broke the page.
- The first fix changed the error message and kept the mode.

**The skill, walked.**
- Step 2 (every symptom): the banner, the odd tabs, the double back control and the browser-Back loop. The wording fix explains none of them. It would have been flagged as a candidate.
- Step 4, question 3 (remove the mechanism or change how it shows?): a clearer error is how it shows. The mechanism is the restored mode. That points straight at it.
- Step 4, question 5 (what would a user see?): walking back-navigation once shows the new-page behaviour.
- **Verdict:** the skill reaches the deeper cause before the human asks. The fix: Back returns to the list exactly as it was left (tab, filters, page), with the item highlighted, and the special mode is removed.

## B. The service whose memory kept growing

**Facts at the start.**
- A background-workflow service grew about 110 MB a day toward its 1 GB limit, was killed, and restarted, interrupting work. It had happened once and was due again.
- Stopgap 1: more memory headroom.
- "Real fix" on trial: switch off an internal cache that never stopped growing, with readings at 24, 48 and 72 hours.

**The push.** "The real fix doesn't seem like a real fix as well."

**Deeper cause.**
- The system's own design started a brand-new workflow every minute for each recurring job: about 12,000 a day, 89% of all workflow starts.
- Each one wrote history nobody read again, and the service's database took about 26 commits a second against the application database's 3.
- A proper fix already existed in the code, switched off: one long-running workflow per job. Its review had found serious issues, and nobody had been assigned to fix them. The team's own analysis had ranked it fourth.

**The skill, walked.**
- Step 2: the extra commit rate is a symptom. A cache switch doesn't explain it. Candidate only.
- Step 4, question 3: the cache is where the history *accumulates*; something *produces* the history. Asking "what writes into it?" leads to the per-minute workflows.
- Step 4, question 4 (did we already analyse this?): the root-cause file and the parked fix were in the team's own records.
- Step 5 (one more why): "why so many workflows?" leads to the design choice: the root cause.
- **Verdict:** the skill reaches it in one pass. Where it would not help: it can't make someone own the parked review findings. That is the lead's job (lead mode: a bug goes to an owner).

## C. The pre-push check that took 45 minutes

**Facts at the start.**
- A code check that runs before every push took over 30 minutes.
- The human: "I feel like there is something critical we are missing … it should've taken 5–10 minutes."
- The agent measured one CPU core busy and about 1 GB of memory.

**First answer.** "Nothing critical was wrong; the slowness came from a cold cache." The agent copied cached
results from another copy of the code. The check stayed slow.

**Deeper causes, found after the push.**
1. The check used one core out of 18.
2. Its cached results were invalidated by any change to a shared import, and the release had changed shared pieces, so nearly every result was stale.
3. Every release started from a fresh copy with no cache at all, so a cold start was the normal state.
4. Running it fully exposed 29 writes the check couldn't read, and three ways the check had been skipped.

The final fix went into the repository, not only the agent's tools: about 2 minutes warm and 22 minutes cold on 12 cores.

**The skill, walked.**
- Step 4, question 10 (would the expected cost have predicted this?): 1,150 files at 2.5–8 seconds each is 45–90 minutes. The agent had just measured that, so the cache explains a *variation*, not the size.
- Step 4, question 2 (is the trigger the normal state?): a fresh copy every release makes "cold" the design, not bad luck. "Nothing critical" fails at once.
- Step 4, question 6 (did the check actually run?): leads to the skipped paths.
- **Where it would not help:** the 29 unreadable writes surfaced only when the check ran in full. No amount of upfront reasoning finds them; the run does. The skill's ladder says so: rung 3 is required.

## D. Short ones

- **A writer's premise.** A writer justified a design with "old rows are never purged." The lead checked the premise in the code before agreeing. The premise decided the design.
- **"Done".** The human was told a feature was done and needed it live for a submission. "Done" had meant built and checked. Since then, every status names which done: written, checked, reviewed or live.
- **The narrow shortlist.** A model shortlist covered only what fit a small budget. A search that named no models changed the shortlist, and the cost table, completely.
- **The human was wrong.** The human insisted an API call was malformed. The agent re-read the cited docs section and the vendor's own error, and showed they agreed with the call. The human then found the real cause in their own account setup. Evidence decided it, in both directions.
