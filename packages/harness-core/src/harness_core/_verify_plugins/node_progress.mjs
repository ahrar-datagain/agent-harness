// Standalone reporter in the owning Node runtime. Only test events count as progress.
import { writeSync } from "node:fs";
import { relative } from "node:path";

const fd = Number(process.env.HARNESS_PROGRESS_FD);
const invocation = process.cwd();
function send(phase, file = "") {
  writeSync(fd, JSON.stringify([phase, file]) + "\n");
}

export default async function* progress(source) {
  send("collection");
  for await (const { type, data } of source) {
    if (type !== "test:dequeue" && type !== "test:complete") continue;
    const file = relative(invocation, data.entryFile || data.file);
    if (!data.entryFile) {
      // The coordinator schedules each file in its own worker.
      send(type === "test:dequeue" ? "worker" : "worker_done", file);
    } else if (type === "test:dequeue") {
      send("call", file);
    } else if (data.details?.type === "test" && !data.skip && !data.todo) {
      send("executed", file);
    } else {
      send("teardown", file);
    }
  }
  send("finished");
  yield "";
}
