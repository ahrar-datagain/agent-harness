// Exercise a snapshot produced by the real CLI. No server, customer data or network access.
import { strict as assert } from "node:assert";
import { execFileSync } from "node:child_process";
import { mkdtemp, mkdir, rm } from "node:fs/promises";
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
      /Manual routing.*Direct T3 notices off.*2 unconnected/,
    );
    assert.match(await page.locator("#subtitle").innerText(), /Snapshot/);
    if (width <= 720) {
      assert.equal(await page.locator("#list").isVisible(), false);
      assert((await page.locator("#details .prompt").boundingBox()).y < 740);
      await page.getByRole("button", { name: /^Show tasks/ }).click();
      assert(await page.locator("#list").isVisible());
    }
    await page.locator("#policy").click();
    assert.match(await page.locator("#coverage").innerText(), /0 unresolved actions/);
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
    await details.locator(".routes button").first().focus();
    await page.keyboard.press("Enter");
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
  const browser = await chromium.launch({ channel: "chrome", headless: true });
  try {
    for (const width of [1280, 728, 390, 320]) await check(browser, width, report);
  } finally {
    await browser.close();
  }
} finally {
  await rm(home, { recursive: true, force: true });
}
