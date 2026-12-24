// One fresh Playwright page per task. The host owns authentication and teardown.
// Never move DOM strings, keystroke values, screenshots, cookie data or URLs into the report.
import { createHash, randomUUID } from "node:crypto";
import { performance } from "node:perf_hooks";

export function sha256(bytes) {
  return createHash("sha256").update(bytes).digest("hex");
}

// Executed inside a page. A form control is counted again only after a committed change.
function observeInputs(binding) {
  if (window !== window.top || document[binding]) return;
  Object.defineProperty(document, binding, {value: true});
  const edited = new WeakSet();
  for (const type of ["click", "keydown", "change"]) {
    document.addEventListener(type, event => {
      if (!event.isTrusted) return;
      // Keyboard activation dispatches a zero-detail click after the keydown.
      if (type === "click" && event.detail === 0) return;
      if (type === "change") {
        const field = event.target;
        if (!(field instanceof HTMLInputElement || field instanceof HTMLTextAreaElement || field instanceof HTMLSelectElement)) return;
        if (field instanceof HTMLInputElement && ["radio", "checkbox", "file", "password"].includes(field.type)) return;
        if (!edited.has(field)) { edited.add(field); return; }
      }
      void window[binding](type);
    }, true);
  }
}

// Compare one decision group at a time. Identical controls on different records
// belong in separate groups. This lightweight check complements a screen reader walk.
function auditGroup(root) {
  const clean = s => (s || "").normalize("NFKC").replace(/\s+/gu, " ").trim().toLowerCase();
  const names = new Set(), labels = new Set();
  let examined = 0, ambiguous = 0, unnamed = 0;
  const selector = 'button, [role="button"], [role="menuitem"], a[href], input[type="button"], input[type="submit"]';
  for (const node of root.querySelectorAll(selector)) {
    if (!node.getClientRects().length || getComputedStyle(node).visibility !== "visible") continue;
    examined++;
    const label = clean(node instanceof HTMLInputElement ? node.value : node.innerText);
    const refs = (node.getAttribute("aria-labelledby") || "").split(/\s+/).filter(Boolean);
    const name = clean(refs.map(id => document.getElementById(id)?.textContent || "").join(" ")) ||
      clean(node.getAttribute("aria-label")) || label || clean(node.getAttribute("title"));
    if (!name || node.closest('[aria-hidden="true"]')) unnamed++;
    if ((label && labels.has(label)) || (name && names.has(name))) ambiguous++;
    if (label) labels.add(label);
    if (name) names.add(name);
  }
  return {examined, ambiguous, unnamed};
}

export async function beginTask(page, context) {
  const {id, role, scope, fixture, mode, items, operator} = context;
  const viewport = page.viewportSize();
  if (!viewport) throw new Error("Run the task with a measured viewport.");
  const metrics = {
    clicks:0, keystrokes:0, repeated_entries:0, backtracks:0, mistakes:0, assists:0,
    navigations:0, popups:0, dialogs:0,
    groups:0, ambiguous:0, unnamed:0,
  };
  const observations = new Map();
  let closed = false, waiting = false, waited = 0, elapsed = null;
  const open = () => { if (closed) throw new Error("Task already finished."); };
  const binding = "observe" + randomUUID().replaceAll("-", "");
  await page.exposeBinding(binding, ({frame}, kind) => {
    if (closed || elapsed !== null || frame !== page.mainFrame()) return;
    if (kind === "click") metrics.clicks++;
    if (kind === "keydown") metrics.keystrokes++;
    if (kind === "change") metrics.repeated_entries++;
  });
  await page.addInitScript(observeInputs, binding);
  await page.evaluate(observeInputs, binding);
  const navigate = frame => { if (frame === page.mainFrame()) metrics.navigations++; };
  const popup = () => { metrics.popups++; };
  page.on("framenavigated", navigate);
  page.on("popup", popup);
  const started = performance.now();
  const measuring = () => {
    open();
    if (elapsed !== null) throw new Error("Interaction measurement already ended.");
  };
  async function endInteraction() {
    measuring();
    if (waiting) throw new Error("Wait still running.");
    if (page.isClosed()) throw new Error("Page closed before measurement finished.");
    await page.evaluate(() => Promise.resolve());
    const current = page.viewportSize();
    if (current?.width!==viewport.width || current?.height!==viewport.height)
      throw new Error("Viewport changed during task.");
    elapsed = performance.now()-started;
    page.off("framenavigated", navigate);
    page.off("popup", popup);
  }

  return {
    endInteraction,
    // Mark only application waits. Do not wrap thinking, reading or typing here.
    async waitFor(condition) {
      measuring();
      if (waiting) throw new Error("Overlapping waits would count time twice.");
      waiting = true;
      const start = performance.now();
      try { return await condition(); }
      finally { waited += performance.now() - start; waiting = false; }
    },
    // The test driver records these on observation. Browser history alone does
    // not tell whether someone went back by mistake or on purpose.
    mark(event) {
      open();
      if (!["backtracks", "mistakes", "assists", "dialogs"].includes(event)) throw new Error("Unknown observation.");
      metrics[event]++;
    },
    async choices(locator) {
      measuring();
      const result = await locator.evaluate(auditGroup);
      if (result.examined) metrics.groups++;
      metrics.ambiguous += result.ambiguous;
      metrics.unnamed += result.unnamed;
      const ok = result.examined > 0 && !result.ambiguous && !result.unnamed;
      observations.set("choice", ok && observations.get("choice") !== false);
      return result;
    },
    // A later success never erases a failure. The project driver owns real
    // actions and independent checks of permissions, state and persistence.
    check(name, passed) {
      open();
      if (name === "choice" || typeof name !== "string" || typeof passed !== "boolean")
        throw new Error("Supply a named outcome. Use choices() for button evidence.");
      observations.set(name, passed && observations.get(name) !== false);
    },
    async finish({visible, persisted, belief, evidence}) {
      open();
      if (elapsed === null) await endInteraction();
      closed = true;
      const outcome = o => ({completed:o.completed, held:o.held});
      return {
        id, role, scope, fixture, mode, items, operator, ...viewport, evidence,
        elapsed_ms:Math.ceil(elapsed), waiting_ms:Math.round(waited),
        ...metrics, visible:outcome(visible), persisted:outcome(persisted), belief,
        passed:[...observations.keys()].filter(k => observations.get(k)),
        failed:[...observations.keys()].filter(k => !observations.get(k)),
      };
    },
  };
}

export function report({plan, revision, writer, venue, runtime}, cases) {
  return {schema:"harness-ux-run/1", plan:sha256(plan), revision, writer, venue, runtime, cases};
}
