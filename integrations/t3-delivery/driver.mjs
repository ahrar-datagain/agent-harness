// Build with the matching T3 release's apps/server import graph. The library
// owns the entire connection lifecycle. No sign-in material crosses stdin.
import { withThreadTools } from "./src/cli/thread.ts";
import * as Effect from "effect/Effect";
import * as Layer from "effect/Layer";
import * as Option from "effect/Option";
import * as Schema from "effect/Schema";
import { Command } from "effect/cli";
import * as NodeServices from "@effect/platform-node/NodeServices";
import * as NodeCrypto from "@effect/platform-node/NodeCrypto";
import * as Fetch from "effect/http/FetchHttpClient";
import * as Net from "@t3tools/shared/Net";
import { deliverPage } from "harness-route";
import { readFileSync } from "node:fs";

async function run(input) {
  const stream = input.stream === true && Array.isArray(input.notices);
  const progress = stream
    ? (index, item) => process.stdout.write(JSON.stringify({ index, item }) + "\n")
    : undefined;
  const program = Command.make("deliver").pipe(
    Command.withHandler(() =>
      withThreadTools(
        {
          baseDir: Option.none(),
          json: true,
          clientLabel: "Agent Harness inbox",
        },
        (tools) =>
          Effect.tryPromise({
            try: (signal) =>
              deliverPage(
                (name, args) =>
                  Effect.runPromise(tools.call(name, args, Schema.Unknown), {
                    signal,
                  }),
                input,
                progress,
              ),
            catch: () => new Error("Delivery unavailable"),
          }).pipe(
            Effect.map((value) => {
              if (!stream) process.stdout.write(JSON.stringify(value) + "\n");
            }),
          ),
      ),
    ),
  );
  await Effect.runPromise(
    Command.runWith(program, { version: "1" })([]).pipe(
      Effect.scoped,
      Effect.provide(
        Layer.mergeAll(
          NodeServices.layer,
          NodeCrypto.layer,
          Net.layer,
          Fetch.layer,
        ),
      ),
    ),
  );
}
try {
  await run(JSON.parse(readFileSync(0, "utf8")));
} catch {
  process.stderr.write(
    "Unable to confirm delivery. Keep the notice pending.\n",
  );
  process.exitCode = 3;
}
