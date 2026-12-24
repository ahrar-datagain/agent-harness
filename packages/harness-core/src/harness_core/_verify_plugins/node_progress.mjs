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
  // Node can close a worker before delivering its file summary. Retain the
  // identity for this stream only, separately from live worker deadlines.
  const registered = new Set();
  const passing = new Set();
  for await (const { type, data } of source) {
    if (type !== "test:dequeue" && type !== "test:complete" && type !== "test:summary") continue;
    const origin = data?.entryFile ?? data?.file;
    if (typeof origin !== "string" || !origin) continue; // Aggregate summary or unknown format.
    const file = relative(invocation, origin);
    if (inline) {
      // Without child processes there is only one aggregate summary. Count
      // concrete cases at their source, never the synthetic empty-file pass.
      if (type === "test:dequeue") send("call", file);
      // Node 22 omits type on plain cases. A skip/todo reason can be "".
      if (type === "test:complete" && data.details?.passed === true &&
          (data.details.type === "test" || data.details.type === undefined) &&
          Number.isSafeInteger(data.testNumber) && data.testNumber > 0 &&
          Number.isSafeInteger(data.line) && data.line > 0 &&
          Number.isSafeInteger(data.column) && data.column > 0 &&
          data.skip === undefined && data.todo === undefined &&
          typeof data.name === "string" && data.name !== file) {
        send("executed", file);
      }
    } else if (type === "test:summary") {
      // Node 22 lacks entryFile on individual cases. The file summary
      // identifies their actual owner even when the file imports tests.
      if (!registered.has(file)) continue;
      const { passed, tests } = data.counts ?? {};
      if (data.success === true && Number.isSafeInteger(passed) &&
          Number.isSafeInteger(tests) && passed > 0 && passed <= tests) {
        passing.add(file);
        if (workers.has(file)) send("teardown", file);
      } else {
        passing.delete(file);
      }
    } else if (!data.entryFile && data.nesting === 0 && data.name === file) {
      if (type === "test:dequeue") {
        registered.add(file);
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
  // Only the last summary for a file is authoritative. A failed retry
  // must be able to supersede a previous pass before we credit the file.
  for (const file of passing) send("executed", file);
  send("finished");
  yield "";
}
