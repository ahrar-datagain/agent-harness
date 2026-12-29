// Only runner events count as progress. Output from a noisy test does not.
import { writeSync } from "node:fs";
import { relative } from "node:path";

const fd = Number(process.env.HARNESS_PROGRESS_FD);
const invocation = process.cwd();
const inline = process.env.HARNESS_NODE_INLINE === "1";
function send(phase, file = "") {
  writeSync(fd, JSON.stringify([phase, file]) + "\n");
}

// Node can end a worker before its file's summary comes, so `registered` keeps every file.
export default async function* progress(source) {
  send("collection");
  const workers = new Set();
  const registered = new Set();
  const lastPassed = new Set();
  for await (const { type, data } of source) {
    if (type !== "test:dequeue" && type !== "test:complete" && type !== "test:summary") continue;
    const origin = data?.entryFile ?? data?.file;
    // The summary of several files names none: https://nodejs.org/api/test.html#event-testsummary
    if (typeof origin !== "string" || !origin) continue;
    const file = relative(invocation, origin);
    if (inline) {
      // Without processes only one summary comes, so each test counts: https://nodejs.org/api/test.html#event-testsummary
      if (type === "test:dequeue") send("call", file);
      // Node 22 leaves out `type` for a plain test, and a reason to skip can be "": https://nodejs.org/api/test.html#event-testcomplete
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
      // Node 22 has no `entryFile` for a test, and this names its file: https://nodejs.org/api/test.html#class-testsstream
      if (!registered.has(file)) continue;
      const { passed, tests } = data.counts ?? {};
      if (data.success === true && Number.isSafeInteger(passed) &&
          Number.isSafeInteger(tests) && passed > 0 && passed <= tests) {
        lastPassed.add(file);
        if (workers.has(file)) send("teardown", file);
      } else {
        lastPassed.delete(file);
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
  for (const file of lastPassed) send("executed", file);
  send("finished");
  yield "";
}
