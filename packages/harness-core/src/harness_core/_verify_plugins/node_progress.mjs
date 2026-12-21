// Only runner events count as progress. Output from a noisy test does not.
import { writeSync } from "node:fs";
import { relative } from "node:path";

const fd = Number(process.env.HARNESS_PROGRESS_FD);
const invocation = process.cwd();
const inline = process.env.HARNESS_NODE_INLINE === "1";
function send(phase, file = "") {
  writeSync(fd, JSON.stringify([phase, file]) + "\n");
}

export default async function* progress(source) {
  send("collection");
  const workers = new Set();
  for await (const { type, data } of source) {
    if (type !== "test:dequeue" && type !== "test:complete" && type !== "test:summary") continue;
    const origin = data.entryFile || data.file;
    if (!origin) continue; // The aggregate summary has no file.
    const file = relative(invocation, origin);
    if (inline) {
      // Without child processes there is only one aggregate summary. Count
      // concrete cases at their source, never the synthetic empty-file pass.
      if (type === "test:dequeue") send("call", file);
      if (type === "test:complete" && data.details?.passed && data.details?.type !== "suite" &&
          !data.skip && !data.todo && data.name !== file) send("executed", file);
    } else if (type === "test:summary") {
      // Node 22 lacks entryFile on individual cases. The file summary
      // identifies their actual owner even when the file imports tests.
      if (data.counts?.passed > 0) send("executed", file);
    } else if (!data.entryFile && data.nesting === 0 && data.name === file) {
      if (type === "test:dequeue") {
        workers.add(file);
        send("worker", file);
      } else {
        workers.delete(file);
        send("worker_done", file);
      }
    } else if (workers.has(file) || workers.size === 1) {
      const owner = workers.has(file) ? file : workers.values().next().value;
      send(type === "test:dequeue" ? "call" : "teardown", owner);
    }
  }
  send("finished");
  yield "";
}
