// Real browser calibration. Only an in-memory fixture is served. Never visit a customer site.
import { strict as assert } from "node:assert";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { test } from "node:test";
import { beginTask, report, sha256 } from "./ux.mjs";

const { chromium } = createRequire(import.meta.url)(process.env.UX_PLAYWRIGHT || "playwright-core");
const plan = readFileSync(new URL("../../skills/walkthrough/references/example/plan.json", import.meta.url));

test("an ambiguous group fails before any write, a named group recovers and survives reload", { timeout: 50000 }, async t => {
  const b = await chromium.launch({channel: "chrome", headless: true});
  t.after(() => b.close());
  const c = await b.newContext({viewport:{width:1440,height:900},serviceWorkers:"block"});
  try {
    let saved = 0;
    await c.route("**/*",route=>route.fulfill({contentType:"text/html", body:
      '<main><label>Reference<input></label><div id="actions">' +
      '<button>Move</button>'.repeat(4) + '</div>' +
      '<div id="other"><button>Move</button></div><div id="empty"><button></button></div>' +
      '<p id="result">'+saved+'</p></main>'}));
    const context={...JSON.parse(plan).cases[0],operator:"b".repeat(64),token:"never include this"};
    const p = await c.newPage();
    const probe = await beginTask(p,context);
    await p.goto("https://example.invalid/");
    const ambiguous = await probe.choices(p.locator("#actions"));
    assert.deepEqual(ambiguous,{examined:4,ambiguous:3,unnamed:0});
    assert.equal((await probe.choices(p.locator("#empty"))).unnamed,1);
    assert.equal((await probe.choices(p.locator("#other"))).ambiguous,0);
    const unexpected={completed:0,held:14};
    const failed=await probe.finish({visible:unexpected,persisted:unexpected,belief:"unsure",evidence:sha256("first")});
    assert(failed.failed.includes("choice"));
    assert.equal(saved,0);
    await p.close();
    const page=await c.newPage();
    const task=await beginTask(page,context);
    await task.waitFor(()=>page.goto("https://example.invalid/"));
    task.check("before",await page.locator("#result").innerText()==="0");
    await page.locator("#actions").evaluate(el=>{
      el.innerHTML='<button>Move 10 ready items</button><button>Inspect 4 held items</button>';
    });
    const good=await task.choices(page.locator("#actions"));
    assert.deepEqual(good,{examined:2,ambiguous:0,unnamed:0});
    const field=page.getByLabel("Reference");
    await field.fill("never include this");
    await field.press("Tab");
    await field.fill("also private");
    await field.press("Tab");
    const button=page.getByRole("button",{name:"Move 10 ready items"});
    task.check("keyboard",await button.evaluate(el=>el===document.activeElement));
    await button.click();
    saved=10;
    task.check("action",saved===10);
    await page.locator("#result").evaluate((el,n)=>{el.textContent=String(n)},saved);
    task.check("visible",await page.locator("#result").innerText()==="10");
    await task.waitFor(()=>page.reload());
    task.check("reload",await page.locator("#result").innerText()==="10");
    task.check("persisted",saved===10);
    task.mark("backtracks");
    task.mark("dialogs");
    await assert.rejects(task.waitFor(()=>task.waitFor(()=>Promise.resolve())),/Overlapping/);
    const outcome={completed:10,held:4};
    const row=await task.finish({visible:outcome,persisted:outcome,belief:"done",evidence:sha256("second")});
    assert.equal(row.clicks,1);
    assert.equal(row.keystrokes,2);
    assert.equal(row.repeated_entries,1);
    assert.equal(row.backtracks,1);
    assert.equal(row.navigations,2);
    assert.equal(row.popups,0);
    assert.equal(row.dialogs,1);
    assert.equal(row.groups,1);
    assert(row.waiting_ms>0 && row.elapsed_ms>=row.waiting_ms);
    assert.deepEqual(row.failed,[]);
    const run=report({plan,writer:"a".repeat(64),revision:"2".repeat(40),venue:"fixture",runtime:b.version()},[row]);
    const json=JSON.stringify(run);
    assert(!/private|never include|example.invalid|Move 10/.test(json));
    assert.equal(run.plan,sha256(plan));
    assert.throws(()=>task.mark("assists"),/finished/);
    await page.close();
  } finally {await c.close();}
});
