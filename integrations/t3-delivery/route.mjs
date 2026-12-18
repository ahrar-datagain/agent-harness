/** Deliver to one explicitly selected live project thread. No idle starts or restarts. */
import { createHash } from "node:crypto";

function requireState(ok) {
  if (!ok) throw new Error("Cannot verify the active destination");
}

export async function deliver(call, input) {
  const { threadId, projectId, batch, text, inspect } = input;
  requireState(
    [threadId, projectId].every((v) => typeof v === "string" && v.trim()),
  );
  const read = () =>
    call("t3_thread_read", {
      threadId,
      limit: 1,
      maxCharsPerItem: 32,
      runLimit: 1,
    });
  const live = (row) => row?.threadId === threadId &&
    row.projectId === projectId && !row.settled && !row.archived &&
    row.status === "running" && row.activeRunId;
  const { thread } = await read();
  requireState(live(thread));
  if (inspect === true) return { verified: true, status: "running" };
  requireState(
    typeof batch === "string" &&
      batch.trim() &&
      typeof text === "string" &&
      text.trim(),
  );
  const clientRequestId =
    "inbox-" +
    createHash("sha256")
      .update(JSON.stringify([projectId, threadId, batch]))
      .digest("hex");
  const receipt = await call("t3_thread_send", {
    threadId,
    mode: "steer",
    message: text,
    clientRequestId,
  });
  requireState(
    receipt.threadId === threadId &&
      typeof receipt.runId === "string" &&
      receipt.runId &&
      typeof receipt.messageId === "string" &&
      receipt.messageId &&
      ["queued", "steered"].includes(receipt.delivery),
  );
  const result = {
    threadId,
    runId: receipt.runId,
    messageId: receipt.messageId,
    delivery: receipt.delivery,
  };
  if (receipt.delivery === "steered") {
    if (receipt.runId !== thread.activeRunId) {
      const { thread: current } = await read();
      requireState(live(current) && current.activeRunId === receipt.runId);
    }
    return result;
  }
  // A queue receipt alone is not delivery. Re-read before promotion so a
  // concurrent operator promotion never leads to a second submission.
  try {
    const { thread: current } = await read();
    if (!live(current)) return result;
    // T3 pages queues in send order. Do not lose the last receipt of a long queue.
    let cursor;
    const visited = new Set();
    do {
      const queued = await call("t3_queue", {
        action: "list",
        threadId,
        limit: 100,
        ...(cursor ? { cursor } : {}),
      });
      if (queued.items.some((item) => item.queuedRunId === receipt.runId)) {
        const moved = await call("t3_queue", {
          action: "promote_to_steer",
          threadId,
          queuedRunId: receipt.runId,
          targetRunId: current.activeRunId,
        });
        if (
          moved.delivery === "steered" &&
          moved.runId === current.activeRunId
        ) {
          result.runId = thread.activeRunId;
          result.delivery = "steered";
        }
        break;
      }
      cursor = queued.nextCursor;
      if (visited.has(cursor)) break;
      visited.add(cursor);
    } while (cursor);
  } catch {
    // Preserve the receipt. The caller follows the message across a promotion.
  }
  return result;
}

// Use one authenticated connection for the entire page. The host still needs
// one identity check and one steer per distinct live destination. Keep the
// existing single-message protocol for approved workspace relays.
export async function deliverPage(call, input, onResult) {
  if (!Object.hasOwn(input, "notices")) return deliver(call, input);
  const { projectId, notices, inspect, text } = input;
  requireState(Array.isArray(notices) && notices.length > 0);
  requireState(new Set(notices.map(row => row.threadId)).size === notices.length);
  requireState(typeof projectId === "string" && projectId.trim());
  requireState(inspect === true || (inspect === false && typeof text === "string" && text.trim()));
  for (const row of notices) {
    requireState(typeof row.threadId === "string" && row.threadId.trim());
    if (!inspect) requireState(typeof row.batch === "string" && row.batch.trim());
  }

  const items = new Array(notices.length);
  let next = 0;
  async function worker() {
    while (next < notices.length) {
      const index = next++;
      const { threadId, batch } = notices[index];
      let attempted = false;
      const tracked = (name, args) => {
        if (name === "t3_thread_send") attempted = true;
        return call(name, args);
      };
      try {
        items[index] = {
          threadId,
          ...await deliver(tracked, { projectId, threadId, batch, text, inspect }),
        };
      } catch {
        items[index] = {threadId, delivery: attempted ? "uncertain" : "deferred"};
      }
      onResult?.(index, items[index]);
    }
  }
  // Limit in-flight RPCs per client, independently of page length. Every
  // destination drains, with at most one promotion in flight per worker.
  await Promise.all(Array.from({length: Math.min(4, notices.length)}, worker));
  return { items };
}
