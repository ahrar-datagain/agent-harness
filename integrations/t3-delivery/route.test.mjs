import test from "node:test";
import assert from "node:assert/strict";
import { deliver } from "./route.mjs";
const args = {
  projectId: "scope",
  threadId: "target",
  batch: "1-3",
  text: "example alert",
};
const thread = { ...args, status: "running", activeRunId: "turn" };
const receipt = {
  threadId: "target",
  runId: "turn",
  messageId: "message",
  delivery: "steered",
};
for (const state of [
  { status: "waiting" },
  { activeRunId: null },
  { settled: true },
  { archived: true },
  { threadId: "other" },
  { projectId: "elsewhere" },
]) {
  test("refuse " + JSON.stringify(state), async () => {
    const seen = [];
    await assert.rejects(
      deliver(async (name) => {
        seen.push(name);
        return { thread: { ...thread, ...state } };
      }, args),
    );
    assert.deepEqual(seen, ["t3_thread_read"]);
  });
}
test("one submission with a stable retry identity", async () => {
  const keys = [];
  const call = async (name, body) => {
    if (name === "t3_thread_read") return { thread };
    assert.equal(name, "t3_thread_send");
    assert.equal(body.mode, "steer");
    keys.push(body.clientRequestId);
    return receipt;
  };
  assert.deepEqual(await deliver(call, args), receipt);
  await deliver(call, args);
  await deliver(call, { ...args, batch: "4-6" });
  assert.equal(keys[0], keys[1]);
  assert.notEqual(keys[0], keys[2]);
});
for (const choice of ["promote", "moved", "lost", "changed"]) {
  test("queue " + choice, async () => {
    let reads = 0,
      sends = 0,
      promotes = 0;
    const call = async (name, body) => {
      if (name === "t3_thread_read")
        return {
          thread:
            reads++ && choice === "changed"
              ? { ...thread, activeRunId: "new" }
              : thread,
        };
      if (name === "t3_thread_send") {
        sends++;
        return { ...receipt, delivery: "queued", runId: "waiting" };
      }
      if (body.action === "list")
        return {
          items: choice === "moved" ? [] : [{ queuedRunId: "waiting" }],
        };
      assert.equal(body.targetRunId, "turn");
      assert.equal(body.queuedRunId, "waiting");
      promotes++;
      if (choice === "lost") throw new Error();
      return receipt;
    };
    const r = await deliver(call, args);
    assert.equal(sends, 1);
    assert.equal(promotes, ["promote", "lost"].includes(choice) ? 1 : 0);
    assert.equal(r.delivery, choice === "promote" ? "steered" : "queued");
    assert.equal(r.messageId, "message");
  });
}
for (const bad of [
  { runId: "other" },
  { messageId: "" },
  { delivery: "answered" },
  { threadId: "wrong" },
]) {
  test("reject receipt " + JSON.stringify(bad), async () => {
    await assert.rejects(
      deliver(
        async (name) =>
          name === "t3_thread_read" ? { thread } : { ...receipt, ...bad },
        args,
      ),
    );
  });
}

test("find a queued receipt beyond the first page", async () => {
  const calls = [];
  const r = await deliver(async (name, body) => {
    if (name === "t3_thread_read") return { thread };
    if (name === "t3_thread_send")
      return { ...receipt, delivery: "queued", runId: "waiting" };
    calls.push(body.cursor ?? body.action);
    if (body.action === "list")
      return body.cursor
        ? { items: [{ queuedRunId: "waiting" }] }
        : { items: [], nextCursor: "second" };
    return receipt;
  }, args);
  assert.deepEqual(calls, ["list", "second", "promote_to_steer"]);
  assert.deepEqual(r, receipt);
});
