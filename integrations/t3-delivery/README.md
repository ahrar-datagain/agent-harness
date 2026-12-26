# Active T3 delivery

This optional client connects a project's existing relay to a running
T3 conversation. It uses the matching T3 CLI's thread tools. No daemon,
provider account, session export or service restart is required. The
relay owns the durable queue, retry identity and receipt checks.

## Build for the installed T3 release

`harness t3-sync --apply` does all of this section for bindings that exist: it builds the client from the tag of the
installed version, also of a nightly, lets it speak to the running T3 without sending anything, and only then replaces the
clients in use. It needs T3's source with that tag and its installed packages (`~/Documents/t3code`, or `--t3-repo`).

**Run it after every switch of T3's version, while T3 runs.** The client opens T3's store itself, and T3 refuses one that is
older or newer than the store. Messages wait until then.

**While T3 is stopped, no client is started.** A client opens the store before it looks for T3, and brings a store that nobody
holds to its own version. The client of a newer T3 would so take the store away from an older one, for example after a way
back. Start a client only through `delivery.ask_t3`. It looks first whether T3's process lives, holds the lock on its store
(`server-owner.sqlite`) and can be reached. It can't cover the moment in which T3 stops: before a store is copied or put back, let no session of the harness run on that machine.

`harness t3-sync --check` asks T3 through each client that is in use, as a delivery does, for the threads of the binding's
project. Nothing is sent. `no_answer` means that T3 gave nothing: it does not run, it has gone to another version, or the
project is gone. `harness doctor` shows the same. A binding that can't be read is `invalid`: `--apply` leaves it as it is,
switches all others, names it and ends with 3.

By hand:

The CLI's TypeScript client is an internal interface. Use the source and
installed dependencies for the release of the T3 that runs here. The `t3` in
the path can be another one. This
integration was exercised with the exact T3 v0.1.16 release tag, Node 24 and esbuild 0.28.2.
Verify the release commit. The same package version can appear on development
commits with an incompatible client. If the server reports that it owns its
database, leave the server and database intact and check the build revision.
Run from this directory. Set `T3` to the prepared T3 source directory and
`ESBUILD` to the absolute path of its esbuild executable. Keep the output
in a private build directory outside the repository. From 0.1.18 on, T3's source also reads files beside itself while it
loads (`rawAsset("….raw.cjs")`). `t3-sync` puts them into the client, and this build by hand does not.

```sh
node --test route.test.mjs
src="$PWD"
(
  cd "$T3/apps/server"
  "$ESBUILD" --bundle --platform=node --target=node24 --format=esm \
    '--external:*.node' \
    --banner:js='import {createRequire as __hRequire} from "node:module";const require=__hRequire(import.meta.url);' \
    --alias:harness-route="$src/route.mjs" --outfile="$OUT/deliver.mjs" <"$src/driver.mjs"
)
```

From the harness root, preview the build digest. Supply the actual target
workspace, project ID and an existing running thread for verification.
For project coordination add `--team` to each installer command. That
requires the enrolled host project to match. It leaves the original
workspace inbox and its client approval unchanged.

```sh
uv run python -I -B integrations/t3-delivery/install.py \
  --workspace "$WORKSPACE" --project-id "$PROJECT" --thread-id "$THREAD" \
  --bundle "$OUT/deliver.mjs" --license "$T3/LICENSE" --version 0.1.16
```

After reviewing the build, repeat with `--verify-sha256` and the digest to
exercise single and page reads without installation or sending a message.
Repeat with `--apply-sha256` and the reviewed digest to activate.

For explicitly authorized project thread routing, add `--team --project-threads`
and supply the current enrolled lead's thread. Verification checks the
active lead and a project-filtered roster. This binds the approval to the
exact team instance. It leaves relay delivery, delegation preferences,
provider profiles, operator trust and project roles alone. Installing a team
client without the extra option removes this capability for that project.
An operator's explicit manual routing decision takes precedence.

Only the active provider uses the native launch tools. The local client
verifies the originating project, identity and first assignment, then returns
the identity hashes and the selected provider and model. For a direct
personal claim, the client checks the attribution of user messages in the
current run. It requests the smallest text window and processes metadata
only. The first message
is used only for matching the generated assignment. No chat is saved.
For presence it pages the active roster and returns statuses for requested
actors only. See the [provider procedure](../../skills/lead-handoff/references/hosts/t3-code.md).
Installation probes the target with a read only. It refuses to activate
on version mismatch or a missing, idle, archived, settled or foreign
thread. A local build includes T3 code under its MIT license. Keep its
license beside the bundle. Do not commit generated bundles.

## Relay contract

The project coordinator uses the page form of this protocol. Rebuild and
review the current bundle before enabling team delivery. A previous client
that does not support pages fails inspection before any send. Single-thread
relays keep their original interface.

A page supplies one project ID, an ordered list of unique destinations
in `notices`, and an explicit `inspect` boolean. Inspection contains no
message. Sending adds a stable batch key per destination and a single
fixed notice. One client connection serves each phase, with up to four
active requests and one result per recipient. A caller requesting
`stream: true` gets one JSON line per completed recipient with the input
index and result. Keep verified lines across an interruption. If a
recipient becomes idle before any send, the client can defer it safely.
Check delivery and read
receipts independently. Unavailable recipients remain deferred. A lost
reply remains uncertain until the recipient catches up.

Read the binding under the harness config directory at
`delivery/<sha256 of the canonical workspace path>.json`. Project
coordination uses `delivery/teams/<same hash>.json` with protocol
`team-v1`. Verify its
workspace, installed T3 version and bundle digest before sending.
The private bundle lives in the harness data directory under
`t3-client/<digest>/deliver.mjs`. Removing the workspace binding disables
new sends from a relay that uses this binding.

Use a bounded process with a private stdin pipe. Supply one JSON object
with `threadId`, `projectId`, a stable `batch` identity and `text`.
Never log the body or put it in command arguments. The preflight form
uses `inspect: true` and omits the body and batch. On a send, the client
uses `mode: steer` and a stable request ID. If the run changes, the client
rechecks the same thread and project before accepting the new receipt or
promoting the original queue entry to the current running turn. It stays queued
if T3 shows another provider or model for it than for its thread: a promotion
could take the thread back to those.

The JSON response identifies the thread, run and message. A queued
response remains pending. Save the receipt before any retry and follow
that same message if it moves to another run. Confirm the provider read
the exact message in the intended thread before acknowledging the
original notice. An unavailable receipt stays pending. On a failed or
interrupted turn, reconcile by identity before retrying. Do not start a
new thread, answer a pending question or wake a settled thread to deliver.
