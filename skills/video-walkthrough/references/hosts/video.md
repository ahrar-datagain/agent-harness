# Codex and other video-capable hosts

Use the installed Video Understanding skill and check the active model's
tools. When enabled in Codex, GPT-6.3 Astra can examine the workflow and
individual time windows. Never assume every account or host exposes it.

- For an existing selected video attachment, use the reference supplied
  by the host. A local file sent to `get_metadata` can be uploaded. Do
  this only if that processing is authorized. Permission to put a file
  in a team folder does not authorize every other destination.
- For a local file approved for processing, call `get_metadata` once.
  Pass the returned reference to `video_view`. Keep the same source,
  frame rate, range and resolution when following a page cursor.
- Use an overview to understand the workflow. For a brief UI event, request
  frames over the narrow time window at the source rate. Include adjacent
  frames and verify returned timestamps against the local scan. Inspect
  the exact extracted frames if sampling skips an event. Do not claim to
  have heard audio unless it was available and inspected.
- For local-only or unavailable video tools, use permitted local playback
  and frame inspection. Report what you could actually inspect. Never
  substitute a description or OCR text for a requested visual review.

[OpenAI's video guide](https://developers.openai.com/api/docs/guides/tools-video-understanding)
explains the time range and sampling model.
