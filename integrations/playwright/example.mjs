// Calibrate the journey on an isolated, in-memory application, with no external requests.
import { strict as assert } from "node:assert";
import { mkdir, readFile, writeFile } from "node:fs/promises";
import { join } from "node:path";
import { chromium } from "playwright-core";
import { beginTask, report, sha256 } from "./ux.mjs";

const source = await readFile(new URL("../../skills/walkthrough/references/example/plan.json", import.meta.url));
const [policy] = JSON.parse(source).cases;
const output = process.argv[2];
if (!output) throw new Error("Provide a new private directory for fixture results.");
await mkdir(output, {mode:0o700});
const save = (path, data) => writeFile(join(output,path),data,{flag:"wx",mode:0o600});
await save("plan.json",source);

const app = "https://example.invalid/";
async function exercise(browser, old, size) {
  const pageSize = { width:policy.width, height:policy.height };
  const ctx=await browser.newContext({viewport:pageSize,serviceWorkers:"block"});
  const ready = size===1 ? 1 : size===14 ? 10 : size-1;
  // All but the last item in the large cohort belong to one queue.
  const allowed = new Set(Array.from({length:ready},(_,n)=>n+1));
  let saved = new Set(), calls = 0, writes = 0;
  const labels = old ? "<button>Move</button>".repeat(4) :
    "<button>Send ready items</button><button>Check held items</button>";
  const html = '<main><div id="actions">'+labels+'</div><p role="status"></p></main>' +
    `<script>
      async function display() {
        const data = await (await fetch("/state")).json();
        document.querySelector("p").textContent=JSON.stringify(data);
      }
      document.querySelector("button").onclick=async () => {
        await fetch("/send",{method:"POST"});
        await display();
      };
      display();
    </script>`;
  try {
    await ctx.route("**/*",route=>{
      const req=route.request(), url=req.url();
      if (!url.startsWith(app)) return route.abort();
      if (url===app) return route.fulfill({contentType:"text/html",body:html});
      if (url===app+"state") return route.fulfill({json:{completed:saved.size,held:size-saved.size}});
      if (url===app+"send" && req.method()==="POST"){
        calls++;
        if (req.headers()["x-fixture-role"]!=="reviewer") return route.fulfill({status:403});
        if (!saved.size){ saved=new Set(allowed); writes++; }
        return route.fulfill({json:{completed:saved.size}});
      }
      return route.fulfill({status:404});
    });
    const page=await ctx.newPage();
    await page.setExtraHTTPHeaders({"x-fixture-role":"reviewer"});
    const task=await beginTask(page,{...policy,items:size,operator:sha256("fixture operator")});
    const result=page.getByRole("status");
    const read=async()=>JSON.parse(await result.innerText());
    await task.waitFor(async()=>{
      await page.goto(app);
      await page.waitForFunction(()=>document.querySelector("p")?.textContent.length);
    });
    task.check("before",(await read()).completed===0);
    const group=await task.choices(page.locator("#actions"));
    assert.equal(group.ambiguous,old?3:0);
    await page.keyboard.press("Tab");
    task.check("focus",await page.evaluate(()=>document.activeElement===document.querySelector("button")));
    const submitted=page.waitForResponse(app+"send");
    await page.keyboard.press("Enter");
    const response=await task.waitFor(()=>submitted);
    task.check("action",response.ok());
    task.check("keyboard",calls===1);
    await task.waitFor(()=>page.waitForFunction(()=>JSON.parse(document.querySelector("p").textContent).completed>0));
    const visible=await read();
    task.check("visible",visible.completed===ready && visible.held===size-ready);
    await task.endInteraction();
    {
      await page.reload();
      await page.waitForFunction(()=>document.querySelector("p")?.textContent.length);
    }
    const reloaded=await read();
    task.check("reload",reloaded.completed===visible.completed && reloaded.held===visible.held);
    const persisted={completed:saved.size,held:size-saved.size};
    task.check("persisted",persisted.completed===ready);
    task.check("members",saved.size===allowed.size && [...saved].every(id=>allowed.has(id)));
    task.check("scope",persisted.completed+persisted.held===size);
    task.check("recovery",reloaded.held===size-ready);
    // Controls use separate pages and never contribute to the operator's effort.
    const peer=await ctx.newPage();
    await peer.goto(app);
    await peer.waitForFunction(()=>document.querySelector("p")?.textContent.length);
    const seen=JSON.parse(await peer.getByRole("status").innerText());
    task.check("next_role",seen.completed===ready);
    const post=p=>p.evaluate(async()=>(await fetch("/send",{method:"POST"})).status);
    task.check("denied",(await post(peer))===403 && writes===1);
    task.check("retry",(await post(page))===200 && writes===1);
    assert.equal(calls,3);
    const proof=JSON.stringify({variant:old?"prior":"current",size,group,calls,writes,visible,persisted});
    const row=await task.finish({visible,persisted,belief:"unknown",evidence:sha256(proof)});
    assert.equal(row.failed.length,old?1:0);
    assert.equal(row.keystrokes,2);
    assert.equal(row.clicks,0);
    assert.equal(row.navigations,1);
    console.log(JSON.stringify({size,actions:group.examined,ambiguous:group.ambiguous,calls,writes}));
    if (size===14){
      await save(row.evidence,proof);
      const run=report({plan:source, revision:sha256(html),writer:sha256("fixture writer"),
        venue:"fixture",runtime:browser.version()},[row]);
      await save(old?"before.json":"after.json",JSON.stringify(run));
    }
  } finally {await ctx.close();}
}

const browser=await chromium.launch({channel:"chrome",headless:true});
try {
  await exercise(browser,true,14);
  for (const size of [1,14,1000]) await exercise(browser,false,size);
} finally {await browser.close();}
