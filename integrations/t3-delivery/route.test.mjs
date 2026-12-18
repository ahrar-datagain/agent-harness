import test from "node:test";
import assert from "node:assert/strict";
import { deliver, deliverPage } from "./route.mjs";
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
      assert.equal(body.targetRunId, choice === "changed" ? "new" : "turn");
      assert.equal(body.queuedRunId, "waiting");
      promotes++;
      if (choice === "lost") throw new Error();
      return { ...receipt, runId: body.targetRunId };
    };
    const r = await deliver(call, args);
    assert.equal(sends, 1);
    assert.equal(promotes, choice === "moved" ? 0 : 1);
    assert.equal(r.delivery, ["promote","changed"].includes(choice) ? "steered" : "queued");
    assert.equal(r.messageId, "message");
    if (choice === "changed") assert.equal(r.runId, "new");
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

test("page delivery isolates failures, preserves order and bounds concurrent RPCs", async () => {
  let active=0, peak=0;
  const sent=new Set();
  const notices=Array.from({length:1000},(_,i)=>({threadId:String(i),batch:"change-"+i}));
  const call=async(name,body)=>{
    if(name==="t3_thread_read"){
      peak=Math.max(peak,++active);
      await new Promise(resolve=>setImmediate(resolve));
      active--;
      return {thread:{...thread,threadId:body.threadId,settled:body.threadId==="12"}};
    }
    assert.equal(name,"t3_thread_send");
    assert.equal(body.mode,"steer");
    assert.equal(sent.has(body.threadId),false);
    sent.add(body.threadId);
    if(body.threadId==="17")throw Error("lost reply");
    return {...receipt,threadId:body.threadId};
  };
  const page={notices,projectId:"scope",text:"A new input"};
  const first=await deliverPage(call,{...page,inspect:true});
  assert.equal(first.items[12].delivery,"deferred");
  assert.equal(sent.size,0);
  const next=await deliverPage(call,{...page,inspect:false});
  assert.equal(peak,4);
  assert.equal(sent.size,999);
  assert.equal(next.items[12].delivery,"deferred");
  assert.equal(next.items[17].delivery,"uncertain");
  assert.equal(next.items[998].threadId,"998");
  assert.equal(next.items[999].delivery,"steered");
  assert.deepEqual(next.items.map(x=>x.threadId),notices.map(x=>x.threadId));
});

test("a steered receipt after a turn change needs a matching live read", async () => {
  let reads = 0;
  const next = { ...receipt, runId: "new" };
  const call = async name => name === "t3_thread_read"
    ? {thread: reads++ ? {...thread, activeRunId: "new"} : thread}
    : next;
  assert.deepEqual(await deliver(call,args),next);
  assert.equal(reads,2);
});

test("an early confirmation survives a slower final recipient", async () => {
  const output = [];
  let resume;
  const first = new Promise(resolve => { resume = resolve; });
  const call = async (name, body) => {
    if (name === "t3_thread_read") return {thread:{...thread,threadId:body.threadId}};
    if (body.threadId === "last") await first;
    return {...receipt,threadId:body.threadId};
  };
  const page = { ...args, inspect:false, notices:[args,{...args,threadId:"last"}] };
  const result = deliverPage(call, page, (i,row) => output.push([i,row]));
  await new Promise(resolve=>setImmediate(resolve));
  assert.deepEqual(output,[[0,receipt]]);
  resume();
  await result;
  assert.equal(output.length,2);
});

test("reject malformed or duplicate page before any contact",async()=>{
  let called=false;
  const call=async()=>{called=true};
  for(const notices of [[args,args],[args,{}],[]]){
    await assert.rejects(deliverPage(call,{...args,notices,inspect:false}));
  }
  assert.equal(called,false);
  assert.deepEqual(await deliverPage(async name=>name==="t3_thread_read"?{thread}:receipt,args),receipt);
});
