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
for (const status of ["idle", "running", "waiting"]) {
  test("a report waits for its turn, also while a question is open: " + status, async () => {
    const seen = [];
    const call = async (name, body) => {
      seen.push([name, body.mode]);
      if (name === "t3_thread_read")
        return { thread: { ...thread, status, activeRunId: null } };
      return { ...receipt, delivery: "queued" };
    };
    const found = await deliverPage(call, {
      projectId: "scope",
      inspect: false,
      queue: true,
      notices: [{ threadId: "target", batch: "night-1", text: "example report" }],
    });
    assert.equal(found.items[0].delivery, "queued");
    // Never a steer, and never the call that answers a question.
    assert.deepEqual(seen, [["t3_thread_read", undefined], ["t3_thread_send", "queue"]]);
  });
}
for (const state of [{ settled: true }, { archived: true }, { projectId: "elsewhere" }]) {
  test("a report wakes nobody who has ended: " + JSON.stringify(state), async () => {
    const seen = [];
    await assert.rejects(
      deliver(async (name) => {
        seen.push(name);
        return { thread: { ...thread, ...state } };
      }, { ...args, queue: true }),
    );
    assert.deepEqual(seen, ["t3_thread_read"]);
  });
}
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

import { createHash } from "node:crypto";
const keyOf = value => createHash("sha256").update(JSON.stringify(value)).digest("hex");
const proof = {purpose:"join", inspect:true, projectId:"scope", threadId:"target"};
const root = {
  ...thread, relationshipToParent:null,worktreePath:null,model:"model-a",providerInstanceId:"provider-a",
  createdBy:"agent",creationSource:"mcp",
};
const opening = {
  type:"user_message",senderThreadId:"parent",sourceThreadId:"target",visibility:"local",
  createdBy:"agent",creationSource:"mcp",text:"Harness project assignment. First run harness team join test",
  textTruncated:false,
};
test("read only the known assignment, return digests without the conversation",async()=>{
  let calls=0;
  const receipt=await deliverPage(async(name, data)=>{
    ++calls;
    assert.equal(name,"t3_thread_read");
    assert.deepEqual(data,{threadId:"target",view:"messages",afterPosition:-1,limit:1,runLimit:1,maxCharsPerItem:20000});
    return {thread:root,items:[opening]};
  },proof);
  assert.deepEqual(receipt,{
    actor:keyOf(["t3","target"]),projectId:"scope",sender:keyOf(["t3","parent"]),
    prompt:keyOf(opening.text),run:keyOf("turn"),model:"model-a",provider:"provider-a",
  });
  assert.equal(calls,1);
});
for (const [label, t, msg] of [
  ["worktree",{worktreePath:"/other"},{}],["child",{relationshipToParent:"subagent"},{}],
  ["foreign project",{projectId:"foreign"},{}],["inactive",{activeRunId:null},{}],
  ["terminal",{settled:true},{}],["archived",{archived:true},{}],
  ["pasted",{}, {createdBy:"user"}],["non-host",{}, {creationSource:"web"}],
  ["inherited",{}, {visibility:"inherited"}],["unattributed",{}, {senderThreadId:null}],
  ["truncated",{}, {textTruncated:true}],["other message",{}, {text:"Hello"}],
  ["internal",{}, {type:"reasoning"}],["foreign source",{}, {sourceThreadId:"foreign"}],
]) {
  test("reject "+label+" before assignment",async()=>{
    await assert.rejects(deliverPage(async(name)=>{
      assert.equal(name,"t3_thread_read");
      return {thread:{...root,...t},items:[{...opening,...msg}]};
    },proof));
  });
}
test("live roster pages, restrict to known actors, omit inactive and unrelated work",async()=>{
  const keys=[keyOf(["t3","target"]),keyOf(["t3","worker"]),keyOf(["t3","stopped"])];
  const seq=[];
  const observed=await deliverPage(async(name,d)=>{
    assert.equal(name,"t3_thread_list");
    assert.equal(d.projectId,"scope");
    assert.ok(d.includeSubagents && d.settled===false && d.limit===100);
    seq.push(d.cursor);
    return {projectId:"scope",threads:d.cursor?
      [{...root,threadId:"worker",status:"waiting"},{...root,threadId:"stopped",settled:true}]:
      [root,{...root,threadId:"private-id",title:"private-title"}],nextCursor:d.cursor?null:2};
  }, {purpose:"roster", projectId:"scope",inspect:true,actors:keys});
  assert.deepEqual(observed,{states:{[keys[0]]:"running",[keys[1]]:"waiting"}});
  assert.deepEqual(seq,[undefined,2]);
});
test("no accidental send or repeated cursor on an unavailable roster",async()=>{
  await assert.rejects(deliverPage(async()=>assert.fail("no writes"),{...proof,inspect:false,text:"no"}));
  let attempts=0;
  await assert.rejects(deliverPage(async(name)=>{
    ++attempts;
    assert.equal(name,"t3_thread_list");
    return {projectId:"scope",threads:[],nextCursor:2};
  },{purpose:"roster",inspect:true,projectId:"scope",actors:[keyOf(["t3","target"])]}));
  assert.equal(attempts,2);
});

import { readFileSync } from "node:fs";
import { runInNewContext } from "node:vm";
// Compile the checked-in host example once, never a tool's output.
const instructions = readFileSync(new URL("../../skills/lead-handoff/references/hosts/t3-code.md",import.meta.url),"utf8");
const native = runInNewContext(instructions.split("```js\n")[1].split("\n```")[0]+"\nstartProjectThreads");
for (const n of [1,2,20]) {
  test("active provider performs one native start for "+n+" outcome(s), even with split stdout",async()=>{
    const tasks = Array.from({length:n},(_,i)=>"goal"+i+"@1");
    const effects = tasks.map(keyOf);
    const tool = n === 1 ? "t3_thread_launch" : "create_threads";
    const payload = {clientRequestId:effects[0],...(n===1 ? {message:"assignment"} : {threads: tasks.map(title=>({title}))})};
    const packet=JSON.stringify({tool,effects,arguments:payload});
    const rows=tasks.map((t,i)=>({threadId:t,runId:"run"+i,link:"link"+i,status:"starting"}));
    let calls=0;
    const host={
      exec_command:async({cmd,workdir})=>{
        assert.equal(workdir,"/work");
        assert.ok(cmd.endsWith("split --generation 1 --request stable "+tasks.join(" ")));
        return {output:packet.slice(0,20),session_id:1};
      },
      write_stdin:async({session_id})=>{assert.equal(session_id,1);return {exit_code:0,output:packet.slice(20)}},
      ["mcp__t3_code__"+tool]:async args=>{
        calls++;
        assert.equal(JSON.stringify(args),JSON.stringify(payload));
        return {structuredContent:n===1?rows[0]:{threads:rows}};
      },
    };
    const accepted=await native(host,"/work",1,"stable",tasks);
    assert.equal(accepted.state,"check_joins");
    assert.equal(accepted.threads.length,n);
    assert.equal(calls,1);
  });
}
test("a lost response, duplicate start id, or replay stops for reconciliation",async()=>{
  const tasks=["first@4","second@6"];
  const effects=tasks.map(keyOf);
  const packet={tool:"create_threads",effects,arguments:{clientRequestId:effects[0],threads:[{},{}]}};
  let calls=0;
  let replayed=false;
  const host={
    exec_command:async()=>({exit_code:0,output:JSON.stringify(replayed?{replayed,effects}:packet)}),
    mcp__t3_code__create_threads:async()=>{
      ++calls;
      if(calls===1) throw Error("lost");
      const row={threadId:"first",runId:"one",link:"first"};
      return {structuredContent:{threads:[row,row]}};
    },
  };
  for (let i=0;i<3;i++) {
    replayed=i===2;
    assert.equal((await native(host,"/work",1,"stable",tasks)).state,"reconcile");
  }
  assert.equal(calls,2);
  await assert.rejects(native(host,"/work",1,"not literal",tasks));
  await assert.rejects(native(host,"/work",1,"stable",["bad name@1","second@2"]));
  await assert.rejects(native({},"/work",1,"stable",tasks));
});

test("live partial starts visible without returning unrelated thread identities", async()=>{
  const batch=keyOf("batch"), first=keyOf("first"), last=keyOf("last"), single=keyOf("single");
  const starts={
    [first]: {tool:"create_threads",batch,slot:0},
    [last]: {tool:"create_threads",batch,slot:1},
    [single]: {tool:"t3_thread_launch",batch:single,slot:0},
  };
  const page=await deliverPage(async(name,d)=>{
    assert.equal(name,"t3_thread_list");
    return {projectId:"scope",nextCursor:null,threads:[
      {...root,threadId:"thread:mcp:issuer:"+batch+":0",status:"starting"},
      {...root,threadId:"thread:mcp:issuer:"+batch+":1",settled:true},
      {...root,threadId:"mcp:launch:single",title:"Project · one · "+single.slice(0,16)},
      {...root,threadId:"mcp:launch:unrelated",title:"Other"},
    ]};
  }, {purpose:"roster",inspect:true,projectId:"scope",actors:[],starts});
  assert.deepEqual(page,{states:{},starts:{[first]:"starting",[single]:"running"}});
});
test("distinguish the saved model from a different active model",async()=>{
  const observed=await deliverPage(async()=>({thread:root,items:[opening],
    recentRuns:[{runId:"turn",executedModel:"selected-before-change",model:"first-request"}]}),proof);
  assert.equal(observed.executedModel,"selected-before-change");
  assert.equal(observed.requestedModel,"first-request");
  assert.equal(observed.model,"model-a");
});

test("verify personal work from the active human request by attribution only", async()=>{
  const direct={...proof,purpose:"direct"};
  const personal={...root,createdBy:"user",creationSource:"web"};
  const source={...opening,createdBy:"user",senderThreadId:undefined,creationSource:"web",messageId:"private-id",runId:"turn",text:"X"};
  const response=await deliverPage(async(name,d)=>{
    assert.equal(name,"t3_thread_read");
    assert.equal(d.maxCharsPerItem,1);
    return {thread:personal,items:[{...source,messageId:"older"},source,opening]};
  },direct);
  assert.equal(response.direct,keyOf("private-id"));
  assert.equal(JSON.stringify(response).includes("private-id"),false);
  for (const [thread,first] of [[root,source],[personal,opening],[personal,{...source,runId:"previous"}],
    [personal,{...source,visibility:"inherited"}],[personal,{...source,senderThreadId:"partner"}],
    [{...personal,relationshipToParent:"subagent"},source],[{...personal,worktreePath:"/other"},source]]) {
    await assert.rejects(deliverPage(async()=>({thread,items:[first]}),direct));
  }
  let reads=0;
  const continued=await deliverPage(async(name,d)=>{
    reads++;
    return {thread:personal,items:d.beforePosition===10?[source]:[{...source,createdBy:"agent"}],
      earlierPosition:reads===1?10:null};
  },direct);
  assert.equal(continued.direct,response.direct);
  assert.equal(reads,2);
});

test("verify standby candidate without waking it and reject ineligible threads", async()=>{
  const req={purpose:"standby",inspect:true,projectId:"scope",threadId:"backup"};
  const calls=[];
  const idle={...root,threadId:"backup",status:"idle",activeRunId:null,settled:false,archived:false,readOnly:false};
  const verified=await deliverPage(async(name,d)=>{
    calls.push(name);
    assert.equal(name,"t3_thread_read");
    assert.equal(d.threadId,"backup");
    return {thread:idle,items:[]};
  },req);
  assert.deepEqual(calls,["t3_thread_read"]);
  assert.equal(verified.actor,keyOf(["t3","backup"]));
  assert.equal(verified.projectId,"scope");
  assert.equal(verified.status,"idle");
  for (const bad of [
    {...idle,settled:true},
    {...idle,archived:true},
    {...idle,readOnly:true},
    {...idle,relationshipToParent:"subagent"},
    {...idle,worktreePath:"/wt"},
    {...idle,projectId:"other"},
    {...idle,threadId:"mismatch"},
  ]) {
    await assert.rejects(deliverPage(async()=>({thread:bad,items:[]}),req));
  }
});

test("deliverPage supports per-notice tailored text", async()=>{
  const sent=[];
  const result=await deliverPage(async(name,d)=>{
    if (name==="t3_thread_read") return {thread:{...root,threadId:d.threadId}};
    sent.push({threadId:d.threadId,message:d.message});
    return {threadId:d.threadId,runId:"turn",messageId:"m-"+d.threadId,delivery:"steered",state:"running"};
  },{
    projectId:"scope",
    inspect:false,
    text:"fallback",
    notices:[
      {batch:"b1",threadId:"t1",text:"delta for writer"},
      {batch:"b2",threadId:"t2"},
    ],
  });
  assert.equal(result.items.length,2);
  assert.deepEqual(sent,[
    {threadId:"t1",message:"delta for writer"},
    {threadId:"t2",message:"fallback"},
  ]);
});
