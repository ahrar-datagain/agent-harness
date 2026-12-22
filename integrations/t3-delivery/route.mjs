/** Deliver to one explicitly selected live project thread. No idle starts or restarts. */
import { createHash } from "node:crypto";

function requireState(ok) {
  if (!ok) throw new Error("Cannot verify the active destination");
}

const hash = (value) => createHash("sha256").update(JSON.stringify(value)).digest("hex");
const actor = (threadId) => hash(["t3", threadId]);

// Only the active provider's own MCP tools start threads. This separately
// installed client has a read-only role in project routing. No text, titles,
// other projects or unrelated thread ids are returned to the caller.
async function projectThreads(call, input) {
  const { projectId, threadId, purpose } = input;
  requireState(input.inspect === true && !input.notices && !input.text &&
    typeof projectId === "string" && projectId.trim());
  if (purpose === "roster") {
    const wanted = new Set(input.actors);
    requireState(Array.isArray(input.actors) && wanted.size === input.actors.length &&
      input.actors.every(a => /^[0-9a-f]{64}$/.test(a)));
    const states = {};
    const starts = {};
    const slots = new Map(), titles = new Map();
    for (const [effect, expected] of Object.entries(input.starts ?? {})) {
      requireState(/^[a-f0-9]{64}$/.test(effect) && /^[a-f0-9]{64}$/.test(expected.batch) &&
        Number.isSafeInteger(expected.slot) && expected.slot >= 0);
      if (expected.tool==="create_threads") slots.set(expected.batch+":"+expected.slot, effect);
      else {
        requireState(expected.tool==="t3_thread_launch" && expected.slot===0 && expected.batch===effect);
        titles.set(effect.slice(0,16),effect);
      }
    }
    let cursor;
    const seen = new Set();
    // Restrict the host scan to current runs. An absent worker is unconfirmed,
    // never implicitly successful, free to replace or safe to wake.
    while (wanted.size || slots.size || titles.size) {
      const page = await call("t3_thread_list", {
        projectId, includeSubagents: true, settled: false,
        statuses: ["preparing", "queued", "starting", "running", "waiting"],
        limit: 100, ...(cursor === undefined ? {} : {cursor}),
      });
      requireState(page.projectId === projectId && Array.isArray(page.threads));
      for (const row of page.threads) {
        requireState(row.projectId === projectId && typeof row.threadId === "string");
        if (row.settled || row.archived) continue;
        const id = actor(row.threadId);
        if (wanted.delete(id)) states[id] = row.status;
        if (row.createdBy!=="agent" || row.creationSource!=="mcp" || row.relationshipToParent!==null) continue;
        // A live match helps locate an uncertain start. Only join may attest
        // origin and assign ownership. No raw thread ids escape this lookup.
        const batch=row.threadId.startsWith("thread:mcp:");
        const index=batch ? slots : titles;
        const key=batch ? row.threadId.split(":").slice(-2).join(":") :
          row.threadId.startsWith("mcp:launch:") && row.title?.startsWith("Project · ") && row.title.slice(-16);
        const effect=index.get(key);
        if (effect) {
          starts[effect]=row.status;
          index.delete(key);
        }
      }
      if (page.nextCursor === null) break;
      cursor = page.nextCursor;
      requireState(Number.isSafeInteger(cursor) && cursor >= 0 && !seen.has(cursor));
      seen.add(cursor);
    }
    return {states,...(input.starts ? {starts} : {})};
  }
  requireState(
    (purpose === "lead" || purpose === "join" || purpose === "direct" || purpose === "standby") &&
    typeof threadId === "string" && threadId.trim()
  );
  if (purpose === "standby") {
    // Verify a non-executing standby candidate without waking it or reading conversation text.
    const page = await call("t3_thread_read", {
      threadId, view: "messages", limit: 1, runLimit: 1, maxCharsPerItem: 1,
    });
    const { thread } = page;
    requireState(
      thread?.threadId === threadId && thread.projectId === projectId &&
      !thread.settled && !thread.archived &&
      thread.worktreePath === null && thread.relationshipToParent === null &&
      !thread.delegatedFrom && !thread.readOnly
    );
    return {
      actor: actor(threadId),
      projectId,
      status: thread.status,
      model: thread.model,
      provider: thread.providerInstanceId,
    };
  }
  const joining = purpose === "join";
  const direct = purpose === "direct";
  const page = await call("t3_thread_read", {
    threadId, view: "messages", limit: direct ? 100 : 1, runLimit: 1,
    ...(joining ? {afterPosition: -1, maxCharsPerItem: 20000} : {maxCharsPerItem: 1}),
  });
  const {thread, items, recentRuns}=page;
  requireState(thread?.threadId === threadId && thread.projectId === projectId &&
    thread.status === "running" && thread.activeRunId && !thread.settled && !thread.archived &&
    thread.worktreePath === null && thread.relationshipToParent === null &&
    !thread.delegatedFrom && !thread.readOnly);
  const current=recentRuns?.find(r => r.runId===thread.activeRunId);
  const result = {actor: actor(threadId), projectId, run: hash(thread.activeRunId),
    model: thread.model, provider:thread.providerInstanceId,
    ...(current ? {executedModel:current.executedModel||null, requestedModel:current.model} : {})};
  if (direct) {
    // Check attribution only. Never return message bodies, and never turn
    // an agent launch, steer, inherited item or rerouted worker into a user.
    requireState(thread.createdBy==="user" && !thread.parentThreadId);
    let slice=page;
    for (;;) {
      const source=slice.items.findLast(item => item.runId===thread.activeRunId &&
        item.type==="user_message" && item.createdBy==="user" && !item.senderThreadId &&
        item.visibility==="local" && item.sourceThreadId===threadId && item.messageId);
      if (source) return {...result, direct:hash(source.messageId)};
      const before=slice.earlierPosition;
      requireState(slice.items.length && Number.isSafeInteger(before) &&
        before>0 && !slice.items.some(item=>item.runId && item.runId!==thread.activeRunId));
      slice=await call("t3_thread_read",{threadId,view:"messages",limit:100,runLimit:1,
        maxCharsPerItem:1,beforePosition:before});
      requireState(slice.thread.threadId===threadId && slice.thread.projectId===projectId &&
        slice.thread.activeRunId===thread.activeRunId && slice.thread.status==="running" &&
        !slice.thread.settled && !slice.thread.archived &&
        (slice.earlierPosition==null || slice.earlierPosition<before));
    }
  }
  if (!joining) return result;
  const first = items?.[0];
  requireState(thread.createdBy === "agent" && thread.creationSource === "mcp" &&
    first?.type === "user_message" && first.sourceThreadId === threadId && first.visibility === "local" &&
    first.createdBy === "agent" && first.creationSource === "mcp" && !first.textTruncated &&
    typeof first.senderThreadId === "string" && first.senderThreadId &&
    typeof first.text === "string" && first.text.startsWith("Harness project assignment."));
  return {
    ...result, sender: actor(first.senderThreadId), prompt: hash(first.text),
  };
}

export async function deliver(call, input) {
  const { threadId, projectId, batch, text, inspect, queue } = input;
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
  // A report by the machine can wait for its turn, so it also goes to a thread at rest. A thread that has ended stays so.
  const open = thread?.threadId === threadId && thread.projectId === projectId &&
    !thread.settled && !thread.archived;
  requireState(queue === true && inspect !== true ? open : live(thread));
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
  if (queue === true) {
    // T3 never gives a queued message to a question, whenever that is asked. A steer is refused only at one moment.
    const { threadId: to, runId, messageId, delivery } = await call(
      "t3_thread_send",
      { threadId, mode: "queue", message: text, clientRequestId },
    );
    requireState(to === threadId && typeof messageId === "string" && messageId);
    return { threadId, runId, messageId, delivery };
  }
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
          result.runId = moved.runId;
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
  if (Object.hasOwn(input, "purpose")) return projectThreads(call, input);
  if (!Object.hasOwn(input, "notices")) return deliver(call, input);
  const { projectId, notices, inspect, text, queue } = input;
  requireState(Array.isArray(notices) && notices.length > 0);
  requireState(new Set(notices.map(row => row.threadId)).size === notices.length);
  requireState(typeof projectId === "string" && projectId.trim());
  requireState(
    inspect === true ||
    (inspect === false &&
      ((typeof text === "string" && text.trim()) ||
        notices.every(row => typeof row.text === "string" && row.text.trim())))
  );
  for (const row of notices) {
    requireState(typeof row.threadId === "string" && row.threadId.trim());
    if (!inspect) {
      requireState(typeof row.batch === "string" && row.batch.trim());
      const body = row.text ?? text;
      requireState(typeof body === "string" && body.trim());
    }
  }

  const items = new Array(notices.length);
  let next = 0;
  async function worker() {
    while (next < notices.length) {
      const index = next++;
      const { threadId, batch, text: noticeText } = notices[index];
      let attempted = false;
      const tracked = (name, args) => {
        if (name === "t3_thread_send") attempted = true;
        return call(name, args);
      };
      try {
        items[index] = {
          threadId,
          ...await deliver(tracked, { projectId, threadId, batch, text: noticeText ?? text, inspect, queue }),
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
