# Active T3 delivery

This optional client connects a project's existing relay to a running
T3 conversation. It uses the matching T3 CLI's thread tools. No daemon,
provider account, session export or service restart is required. The
relay owns the durable queue, retry identity and receipt checks.

## Build for the installed T3 release

The CLI's TypeScript client is an internal interface. Use the source and
installed dependencies for the release reported by `t3 --version`. This
integration was exercised with T3 0.1.16, Node 24 and esbuild 0.28.2.
Run from this directory. Set `T3` to the prepared T3 source directory and
`ESBUILD` to the absolute path of its esbuild executable. Keep the output
in a private build directory outside the repository.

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

```sh
uv run python -I -B integrations/t3-delivery/install.py \
  --workspace "$WORKSPACE" --project-id "$PROJECT" --thread-id "$THREAD" \
  --bundle "$OUT/deliver.mjs" --license "$T3/LICENSE" --version 0.1.16
```

After reviewing the build, repeat with `--apply-sha256` and the digest.
Installation probes the target with a read only. It refuses to activate
on version mismatch or a missing, idle, archived, settled or foreign
thread. A local build includes T3 code under its MIT license. Keep its
license beside the bundle. Do not commit generated bundles.

## Relay contract

Read the binding under the harness config directory at
`delivery/<sha256 of the canonical workspace path>.json`. Verify its
workspace, installed T3 version and bundle digest before sending.
The private bundle lives in the harness data directory under
`t3-client/<digest>/deliver.mjs`. Removing the workspace binding disables
new sends from a relay that uses this binding.

Use a bounded process with a private stdin pipe. Supply one JSON object
with `threadId`, `projectId`, a stable `batch` identity and `text`.
Never log the body or put it in command arguments. The preflight form
uses `inspect: true` and omits the body and batch. On a send, the client
uses `mode: steer` and a stable request ID. It can promote its own queued
submission only while the same run remains active.

The JSON response identifies the thread, run and message. A queued
response remains pending. Save the receipt before any retry and follow
that same message if it moves to another run. Confirm the provider read
the exact message in the intended thread before acknowledging the
original notice. An unavailable receipt stays pending. On a failed or
interrupted turn, reconcile by identity before retrying. Do not start a
new thread, answer a pending question or wake a settled thread to deliver.
