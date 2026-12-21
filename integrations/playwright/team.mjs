// Exercise a snapshot produced by the real CLI. No server, customer data or network access.
import { strict as assert } from "node:assert";
import { execFileSync } from "node:child_process";
import { mkdtemp, mkdir, readFile, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import { chromium } from "playwright-core";

const home = await mkdtemp(join(tmpdir(), "harness-team-"));
const cwd = join(home, "example");
const cli = resolve(".venv/bin/harness");
function team(thread, ...args) {
  return execFileSync(cli, ["team", ...args], {
    cwd,
    timeout: 15000,
    encoding: "utf8",
    env: { HOME: home, T3CODE_THREAD_ID: thread, PATH: process.env.PATH },
  });
}
async function checkPrompt(page, font) {
  const prompt = page.locator("#details .prompt");
  const box = await prompt.boundingBox();
  const action = await prompt.locator("h3 + p").boundingBox();
  const viewport = page.viewportSize();
  const scrollY = await page.evaluate(() => window.scrollY);
  const geometry = JSON.stringify({ font, viewport, scrollY, prompt: box, action });
  assert.equal(scrollY, 0, geometry);
  assert(box && box.y < 740, `Next action must start above 740px: ${geometry}`);
  assert(
    action &&
      action.height > 0 &&
      action.y >= 0 &&
      action.y + action.height <= viewport.height &&
      action.x >= 0 &&
      action.x + action.width <= viewport.width,
    `First action must fit before scrolling: ${geometry}`,
  );
}
async function check(browser, width, report) {
  const ctx = await browser.newContext({ viewport: { width, height: 850 }, serviceWorkers: "block" });
  try {
    let calls = 0;
    await ctx.route("**/*", (route) => {
      calls++;
      return route.abort();
    });
    const page = await ctx.newPage();
    page.setDefaultTimeout(5000);
    const errors = [];
    page.on("pageerror", (err) => errors.push(err.message));
    await page.setContent(report);
    const list = page.locator("#list button");
    assert.equal(await list.count(), 3);
    assert.match(
      await page.locator("#policy").innerText(),
      /Manual routing.*Direct T3 notices off.*3 unconnected/,
    );
    assert.match(await page.locator("#subtitle").innerText(), /Snapshot/);
    if (width <= 720) {
      assert.equal(await page.locator("#list").isVisible(), false);
      await checkPrompt(page, "default");
      if (width === 320) {
        // Wider system fonts wrap the owner and reviewer onto separate lines.
        const style = await page.addStyleTag({
          content: 'body { font-family: "DejaVu Sans", Verdana, system-ui; }',
        });
        const [owner, reviewer] = await page.locator("#details .stack > span").evaluateAll(
          (labels) => labels.map((label) => label.getBoundingClientRect().top),
        );
        assert(reviewer > owner, "Wide-font control did not wrap the two assignees");
        await checkPrompt(page, "wide");
        await style.evaluate((node) => node.remove());
      }
      await page.getByRole("button", { name: /^Show tasks/ }).click();
      assert(await page.locator("#list").isVisible());
    }
    await page.locator("#policy").click();
    assert.match(await page.locator("#coverage").innerText(), /0 external actions to reconcile/);
    assert.match(await page.locator("#coverage").innerText(), /No T3 route/);
    assert.match(await page.locator("#coverage").innerText(), /Decisions and shared interfaces/);
    assert.match(await page.locator("#coverage").innerText(), /Reserved work/);
    assert.match(await page.locator('[data-key="check"]').innerText(), /Due/);
    await page.locator("#policy").click();
    assert.match(await page.locator('[data-key="map"]').innerText(), /Blocks 1 task/);
    await page.getByRole("button", { name: /^Waiting/ }).click();
    await page.getByRole("searchbox").fill("deployment");
    await page.locator('[data-key="check"]').click();
    const details = page.locator("#details");
    assert.match(await details.innerText(), /Wait for the required tasks/);
    assert.match(
      await details.locator(".routes button").first().innerText(),
      /Blocking[\s\S]*Quality review/,
    );
    if (width <= 720) await details.locator(".routes button").first().click();
    else {
      await details.locator(".routes button").first().focus();
      await page.keyboard.press("Enter");
    }
    assert.equal(await details.locator("h2").innerText(), "Confirm the changed contract");
    assert.match(await details.innerText(), /Three groups/);
    assert.equal(await page.getByRole("searchbox").inputValue(), "deployment");
    assert.equal(await list.count(), 1);
    await page.getByRole("button", { name: /Back to check/ }).click();
    assert.equal(await details.locator("h2").innerText(), "Verify the deployment");
    assert.equal(
      await page.getByRole("button", { name: /^Waiting/ }).getAttribute("aria-pressed"),
      "true",
    );
    await page.getByRole("button", { name: /^All/ }).click();
    await page.getByRole("searchbox").fill("cleanup");
    assert.equal(await list.count(), 1);
    assert.equal(await details.locator("h2").innerText(), "Remove verified test copies");
    assert.match(await details.innerText(), /Owner has 3 open tasks/);
    await page.getByRole("button", { name: "Also assigned · map" }).click();
    assert.match(await details.innerText(), /Three groups/);
    await page.getByRole("button", { name: /Back to cleanup/ }).click();
    assert.match(await details.innerText(), /Remove verified test copies/);
    await page.getByRole("searchbox").fill("does-not-exist");
    assert.equal(await list.count(), 0);
    await page.getByRole("searchbox").fill("");
    await page.getByRole("button", { name: /^Waiting/ }).click();
    assert.equal(await list.count(), 1);
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
    assert.deepEqual(errors, []);
    assert.equal(calls, 0);
    console.log("Private task graph, keyboard navigation, filters and layout passed at", width);
  } finally {
    await ctx.close();
  }
}

async function largeGraph() {
  // Use the same signed-in role projection and skewed dependency fixture as the
  // storage tests. A single prerequisite has 999 consumers, plus unrelated work.
  const source = `
import os,runpy
from pathlib import Path
from harness_core import paths,files
from harness_core.coordination import board,engine,commands
from harness_core.coordination.store import Store
from harness_core.coordination.view import View
test=runpy.run_path("packages/harness-core/tests/test_coordination_cost.py")
home=Path.home()
root=home/"full"
root.mkdir()
s=Store(paths.resolve({"HOME":str(home)}),root)
commands.initialize(s,test["LEAD"],name="Release checks")
engine.execute(s,test["LEAD"],dict(op="topic",id="shared",version=0,source="abc",note="Shared input",request="root",generation=1))
test["seed"](s,1000,test["WRITER"])
test["seed"](s,10000,test["OTHER"])
with s.open() as db:
    doc=View(s,db,test["WRITER"]).board(complete=True)
assert len(doc["tasks"])==1000
assert all(t["owner"]==test["WRITER"] for t in doc["tasks"])
files.atomic_write(home/"many.html",board.html(doc).encode())
`;
  execFileSync(resolve(".venv/bin/python"), ["-IB", "-c", source], {
    env: { HOME: home, PATH: process.env.PATH },
    timeout: 30000,
  });
  return readFile(join(home, "many.html"), "utf8");
}

async function checkFanout(browser, width, report) {
  const ctx = await browser.newContext({
    viewport: { width, height: 900 },
    hasTouch: width < 720,
    serviceWorkers: "block",
  });
  try {
    let calls = 0;
    await ctx.route("**/*", (route) => {
      calls++;
      return route.abort();
    });
    const page = await ctx.newPage();
    const errors = [];
    page.on("pageerror", (err) => errors.push(err.message));
    page.setDefaultTimeout(7500);
    await page.setContent(report);
    const links = page.locator(".routes [data-link]");
    const height = await page.evaluate(() => document.documentElement.scrollHeight);
    // A 999-item edge used to make the page more than 100,000 pixels high.
    assert(height < 5 * 900);
    assert.equal(await links.count(), 4);
    assert.equal(await page.locator("#list [data-key]").count(), 20);
    if (width < 720) await page.locator("#picker").click();
    await page.getByRole("button", { name: "Next tasks", exact: true }).click();
    assert.equal(await page.locator("#list [data-key]").first().getAttribute("data-key"), "n23");
    await page.getByRole("button", { name: "Previous tasks", exact: true }).click();
    await page.getByRole("button", { name: "Next dependents", exact: true }).click();
    assert.equal(await links.first().getAttribute("data-link"), "n8");
    await page.getByRole("searchbox", { name: "Find dependents" }).fill("n1002");
    assert.equal(await links.count(), 1);
    const follow = async () => (width < 720 ? links.first().tap() : links.first().click());
    await follow();
    assert.match(await page.locator("#details .prompt").innerText(), /Still blocking/);
    await page.locator("#back").click();
    assert.equal(await page.getByRole("searchbox", { name: "Find dependents" }).inputValue(), "n1002");
    await page.locator("#search").fill("n1002");
    assert.equal(await page.locator("#list [data-key]").count(), 1);
    await follow();
    await page.locator("#back").click();
    assert.equal(await page.locator("#search").inputValue(), "n1002");
    await page.locator("#search").fill("n1003");
    assert.equal(await page.locator("#list [data-key]").count(), 0);
    assert.equal(calls, 0);
    assert.deepEqual(errors, []);
    console.log("1,000-task graph, 10,000 unrelated tasks, lookup and return verified", {
      width,
      height,
    });
  } finally {
    await ctx.close();
  }
}
async function checkTransfer(browser, width, report) {
  const ctx=await browser.newContext({
    viewport: {width,height:850}, hasTouch: width < 720, serviceWorkers: "block",
    colorScheme: width < 720 ? "dark" : "light",
  });
  try {
    let calls=0;
    await ctx.route("**/*",route=>{calls++;return route.abort()});
    const page=await ctx.newPage();
    const errors=[];
    page.on("pageerror",err=>errors.push(err.message));
    page.setDefaultTimeout(7500);
    await page.setContent(report);
    const controls = page.locator("#takeover-title");
    const detail = page.locator("#details");
    const act = async (control) => {
      if(width<720) return control.tap();
      await control.focus();
      return page.keyboard.press("Enter");
    };
    const fits = async () => assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth <= innerWidth), true);
    assert.match(await controls.innerText(),/1 external action to reconcile · 1 challenged/);
    assert.match(await page.locator("#handover").innerText(),/Overdue/);
    assert.match(await page.locator("#handover").innerText(),/Due now/);
    assert.equal(await page.getByRole("button",{name:/^Closed/}).count(),0);
    assert.match(await page.locator("#term").innerText(),/transfer due/);
    assert(await page.locator("#takeover").evaluate(e=>e.open));
    await act(page.locator("#policy"));
    await page.getByRole("searchbox",{name:"Find unconnected participants"}).fill("You");
    assert.match(await page.locator("#coverage").innerText(), /1–1 of 1/);
    assert.match(await page.locator("#coverage").innerText(), /0 paused tasks · 1 handed back/);
    await act(page.locator("#policy"));
    await act(page.getByRole("button",{name:/^Waiting/}));
    await fits();
    await act(page.locator('[data-open="schedule"]').first());
    assert.equal(await page.getByRole("button",{name:/^All/}).getAttribute("aria-pressed"),"true");
    assert.match(await detail.innerText(),/Unresolved deploy · [0-9a-f]{64}/);
    assert.match(await detail.innerText(),/Time to serving · below 600 seconds/);
    assert.equal(await detail.locator(".steps li[data-done=true]").count(),2);
    await fits();
    await act(detail.getByText(/Who used this input/).first());
    await act(detail.locator('[data-consumer="recover"]').first());
    assert.match(await detail.innerText(),/scheduler and the worker name different deployments/);
    assert.match(await detail.innerText(),/Two reader observations/);
    assert.match(await detail.innerText(),/Raised by[\s\S]*Recovery/);
    await act(detail.getByText(/Evidence and judgment/));
    assert.match(await detail.innerText(),/recovery worker/);
    await fits();
    await act(page.locator("#back"));
    assert.match(await detail.innerText(),/Unresolved deploy/);
    const ref=await detail.innerText();
    const job=ref.match(/Unresolved deploy · ([0-9a-f]{64})/)[1];
    await page.locator("#search").fill(job);
    assert.equal(await page.locator("#list [data-key]").count(),1);
    await page.locator("#search").fill("protocol-3");
    assert.equal(await page.locator("#list [data-key]").count(),2);
    await page.locator("#search").fill("");
    if(width<720) assert(await page.locator("#list").evaluate(list=>list.scrollHeight<=list.clientHeight+1));
    await act(controls);
    await act(page.locator('[data-open="measure"]').first());
    assert.match(await detail.innerText(),/Verify the saved record from another account/);
    assert.match(await detail.innerText(),/outgoing lead owns this work/);
    await act(controls);
    await act(page.locator('[data-open="inventory"]').last());
    assert.match(await detail.innerText(),/Read-only inventory/);
    assert.match(await detail.innerText(),/Every 24 hours/);
    assert.equal(await page.getByRole("button",{name:/^Delete|^Approve|^Restart/i}).count(),0);
    await fits();
    assert.equal(calls,0);
    assert.deepEqual(errors,[]);
    console.log("Handover, live job identity, peer challenge, returned work and read-only inventory at", width);
  } finally {
    await ctx.close();
  }
}
try {
  await mkdir(cwd);
  team("lead", "init", "--name", "Example release");
  const owner = team("author", "identity").trim();
  const reviewer = team("reviewer", "identity").trim();
  const g = ["--generation", "1"];
  team(
    "lead",
    "topic",
    "mapping",
    "--origin",
    "interface",
    "--version",
    "0",
    "--note",
    "Three groups",
    "--source",
    "verified-7",
    ...g,
  );
  for (const [id, title, options] of [
    ["map", "Confirm the changed contract", ["--needs", "mapping", "--claims", "planning"]],
    ["check", "Verify the deployment", ["--after", "map", "--due", "2045-01-02"]],
    ["cleanup", "Remove verified test copies", ["--parent", "map"]],
  ]) {
    team(
      "lead",
      "work",
      id,
      "--objective",
      title,
      "--owner",
      owner,
      "--reviewer",
      reviewer,
      "--done-when",
      "Confirmed",
      ...options,
      ...g,
    );
  }
  team("author", "refresh", "cleanup");
  team("author", "apply", "cleanup", "--version", "5", "--note", "Reviewed", ...g);
  team("lead", "label", "--member", owner, "--label", "Scheduler", ...g);
  team("lead", "label", "--member", reviewer, "--label", "Quality review", ...g);
  team("author", "refresh", "map");
  team("author", "apply", "map", "--version", "3", "--note", "Read the inputs", ...g);
  team(
    "author",
    "submit",
    "map",
    "--version",
    "3",
    "--result",
    "Three groups",
    "--evidence",
    "run-1",
    ...g,
  );
  const report = team("lead", "board", "--html");
  const many = await largeGraph();
  const transfer = execFileSync(resolve(".venv/bin/python"), ["-IB", "integrations/playwright/team_handover.py"], {
    env: { HOME: home, PATH: process.env.PATH },
    timeout: 30000,
    encoding:"utf8",
  });
  const browser = await chromium.launch({ channel: "chrome", headless: true });
  try {
    for (const width of [1280, 728, 390, 320]) await check(browser, width, report);
    for (const width of [1280, 390]) await checkFanout(browser, width, many);
    for (const width of [1280, 728, 390, 320]) await checkTransfer(browser, width, transfer);
  } finally {
    await browser.close();
  }
} finally {
  await rm(home, { recursive: true, force: true });
}
