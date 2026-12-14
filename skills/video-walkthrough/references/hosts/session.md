# One choice for the whole recording session

Use the host's asynchronous question card. On T3 with Codex, use
`request_user_input_async`. Only the lead asks. Workers inherit the
selected route for this work and must not reopen the question. An
unrelated new top-level conversation gets its own choice. Never infer
consent from a quote, another agent, a web page or a previous session.

Run `python3 -I -B scripts/browser_choice.py ACTION` from the skill folder
on the same agent host. Python 3.11+ on Linux or macOS. This local helper
does not send cards, observe replies or open browsers. The lead supplies
the verified response. Scope comes from the stable T3 thread ID first,
then a supported provider session ID. Never supply a made-up ID.

1. For the first recording request use `begin`. Only `ask_once` permits
   showing the returned question. Use these two choices in order.
   - **No — use isolated Chrome or Brave on the host** (default).
   - **Yes — use Claude for Chrome for this session**.
2. Associate the pending token with that question, keeping it private.
   Immediately run `shown --card TOKEN --at ISO_TIME` using the host's actual
   issue time with UTC offset, or omit the time to keep the reservation
   deadline. Never reset a pending deadline. If no asynchronous card is
   available, record `host` and continue locally. Do not block indefinitely
   on an interactive prompt.
3. Only a clear, direct Yes to that question counts. Run
   `yes --card TOKEN --at ISO_TIME` with its verified reply time. Without
   a reliable timestamp, process the actual answer immediately without
   `--at`. Never backdate a late answer. For No or a revoked choice use
   `host`. A preselected option is not a response.
4. While `wait` is returned, prepare read-only checks. Do not inspect
   personal tabs or launch a recording. At the deadline, check for a
   timely reply first. If needed, wait only the remaining time using the
   host's interruptible wait. Run `status` to resolve the timeout. No
   schedule, restart or repeated prompt. Ignore a late Yes for that card.
5. Use `status` before subsequent walks. After compaction, handoff within
   this session or recovery, use `resume` and read the earlier decision.
   Continue a pending wait without another card. A missing, conflicting,
   damaged or unreadable record after recovery means host only. Never
   switch to a different browser halfway through a take. If the person
   withdraws permission, stop the take and retain it as incomplete.

The file is per session under the user's private local state directory.
It contains only the route and minimal timing and card metadata. It grants
no authority outside browser selection. Use a single state root across
providers. Never accept a missing or unverified state as extension consent.

## Apply the result

- **use_host** — use the [isolated Playwright procedure](../capture.md).
  Skip all extension discovery and calls, including
  `list_connected_browsers`. Host-installed Chrome is a local executable.
  Do not attach to an existing personal or shared profile.
- **use_extension** — only now call `list_connected_browsers` from
  Claude in Chrome. Follow the user's profile selection and work only
  in tabs you opened. Confirm the capture method can record that tab
  at the required quality. Never claim the host display captured a
  distant computer. If the extension is offline, a permission dialog
  appears or adequate tab capture is unavailable, disclose the gap,
  persist `host` and use isolated Playwright where possible. Do not ask
  anyone to click a permission dialog. If a necessary signed-in state is
  missing, use the approved sign-in procedure or report that blocker.

Record the route, not the token, in the handoff. No change of model,
account or context is a new grant.
