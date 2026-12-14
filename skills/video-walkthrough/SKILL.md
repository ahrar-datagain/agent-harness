---
name: "video-walkthrough"
description: "Use to record a full workflow video, review existing footage for split-second UI defects or verify a requested walkthrough upload. Skip ordinary QA and screenshot-only requests."
---

# Video walkthrough

Deliver a complete business journey and a separate timestamped review of
momentary failures. Use project settings and the latest user directions.
Keep private values outside this skill.

## Select the job

- **Record a workflow.** Confirm the intended outcome, starting state,
  data variants, role sequence and actual target build. Use the session
  choice below before touching any browser. Follow [capture](references/capture.md).
- **Review a supplied video.** Go directly to [frame review](references/review.md).
  Do not ask a browser question, open a live site or rerun the workflow.
- **Deliver a recording.** Check the final file and use [delivery](references/delivery.md).
  Reuse verified evidence. Do not start a second recording for an upload.

## Choose a browser once per session

Default to isolated Playwright with host Chrome. Use Brave if selected.
Follow the [session procedure](references/hosts/session.md) with the
[choice helper](scripts/browser_choice.py). Honor a host-only instruction
immediately. Otherwise ask one nonblocking card per session. Only an
explicit Yes within 60 seconds selects Claude for Chrome on the personal
browser. Keep the decision across recordings, model switches and compaction.
Honor revocation immediately. Never probe the extension as a fallback.

## Walk the actual workflow

1. Use the requested QA or production environment and existing grants.
   Carry out actions and delivery explicitly requested or clearly implied
   by the task, subject to current project restrictions. “Show production”
   alone grants no permission to mutate it. Check only a missing decision.
2. Use the project's walkthrough tools and Centaur's operator checks when
   available. Record one full video per workflow from the actual entry point
   through decisions, handoffs, waits, saved result, reload and next reader.
   Include the source and user-facing output where relevant. Show who is
   acting and distinguish real roles from simulations. Preserve useful
   business detail. Keep authentication secrets outside the capture.
3. Keep the full original and requested screenshots. Label interrupted
   or blocked work.
4. Review the entire source with [the frame procedure](references/review.md).
   Use the [local timing and pixel scanner](scripts/frame_scan.py) alongside
   the existing frame analysis tool and, when available and authorized,
   native video understanding. Inspect exact neighboring frames and check
   the business consequence before classifying a defect.
5. Apply [the title and delivery rules](references/delivery.md). Use only
   the verified destination. Check the uploaded copy, preserve the existing
   sharing settings and keep technical analysis separate from team videos.

## Return the result

Give the workflow, environment and build, roles actually covered, data
variants, duration, observed capture quality, gaps, final outcome, and
verified links or precise delivery status. Lead with consequential issues.
For each, give the timestamp, visible behavior, expected behavior, impact,
corroborating evidence and next check. State what could not be verified.
A finished recording is not proof of a correct workflow.

Always close the contexts, tabs and processes this walk owns. Verify
shutdown. Preserve shared browsers and the sole unverified original.
