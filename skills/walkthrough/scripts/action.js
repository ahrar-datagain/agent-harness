// The same function runs in a preview tab and in a browser controlled by a walk.
(() => {
  function arm({event = "click", buttons, target, area, feedback, ready, timeoutMs}) {
    if ("walkTiming" in window) throw Error("Finish the previous action first");
    if (!Element.prototype.checkVisibility) throw Error("Visibility check unavailable");

    // Wall time covered by one or more intervals, clipped to the action.
    function covered(spans, start, end) {
      let cursor = start, total = 0;
      for (const [from, to] of spans.sort((a, b) => a[0] - b[0])) {
        total += Math.max(0, Math.min(to, end) - Math.max(from, cursor));
        cursor = Math.max(cursor, to);
      }
      return total;
    }

    function visible(el, usable) {
      if (!(el instanceof Element) || !el.checkVisibility({
        opacityProperty: true, visibilityProperty: true, contentVisibilityAuto: true
      })) return false;
      if (usable && el.closest(':disabled,[inert],[aria-hidden="true"],[aria-disabled="true"],[aria-busy="true"],[role="progressbar"]'))
        return false;
      const r = el.getBoundingClientRect();
      const left = Math.max(0, r.left), right = Math.min(innerWidth, r.right);
      const top = Math.max(0, r.top), bottom = Math.min(innerHeight, r.bottom);
      return left < right && top < bottom &&
        el.contains(document.elementFromPoint((left + right) / 2, (top + bottom) / 2));
    }

    if (!["click", "keydown", "beforeinput", "input", "change", "pointermove", "wheel"].includes(event))
      throw Error("Choose the trusted event that starts this action");
    if (event === "pointermove" ? ![0, 1].includes(buttons) : buttons !== undefined)
      throw Error("Only pointer movement needs buttons (0 for a sweep, 1 for a drag)");
    if (!Number.isFinite(timeoutMs) || timeoutMs <= 0 || timeoutMs > 2147483647)
      throw Error("Supply the walk's remaining timeout in milliseconds");
    if ([target, area, ready].some(rule => typeof rule !== "string" || !rule.trim()))
      throw Error("Supply structural selectors for the target, area and result");
    const control = document.querySelector(target);
    const region = document.querySelector(area);
    if (!control || !region || document.hidden) throw Error("Check the target and area in a visible tab");
    function match(rule, usable) {
      const el = document.querySelector(rule);
      return visible(el, usable) && (!usable || region.contains(el)) ? el : null;
    }
    const old = match(ready, true);
    const prior = feedback && match(feedback, false);
    let sawFeedback = false, reading = false;
    let startAt, first, result, candidate, frame, changes = 0, outside = 0;
    let overhead = 0, delay, finished, readFrame, wake;
    const observers = [], requests = [], tasks = [], frames = [];
    const supported = window.PerformanceObserver?.supportedEntryTypes ?? [];
    const mutations = new MutationObserver(records => {
      const now = performance.now();
      for (const record of records) {
        if (region.contains(record.target)) changes++;
        else outside++;
      }
      overhead += performance.now() - now;
    });

    function observe(type, collect) {
      if (!supported.includes(type)) return;
      const observer = new PerformanceObserver(list => collect(list.getEntries()));
      observer.observe({type});
      observers.push(() => {
        collect(observer.takeRecords());
        observer.disconnect();
      });
    }

    function stop(reason) {
      if (finished) return;
      clearTimeout(timer);
      cancelAnimationFrame(frame);
      cancelAnimationFrame(readFrame);
      wake?.();
      window.removeEventListener(event, begin, true);
      document.removeEventListener("visibilitychange", hidden);
      window.removeEventListener("pagehide", hidden);
      mutations.disconnect();
      for (const disconnect of observers) disconnect();
      const end = result ?? performance.now();
      if (startAt == null) {
        finished = {first_ms: null, usable_ms: null, reason, confidence: "unavailable"};
        return;
      }
      const inWindow = ([a, b]) => b > startAt && a < end;
      const data = requests.filter(inWindow);
      const work = tasks.filter(inWindow);
      const network = covered(data, startAt, end);
      const busy = covered(work, startAt, end);
      const union = covered([...data, ...work], startAt, end);
      const elapsed = t => t == null ? null : Math.round(t - startAt);
      const haveData = supported.includes("resource");
      const haveTasks = supported.includes("longtask");
      finished = {
        first_ms: elapsed(first), usable_ms: elapsed(result), observed_ms: elapsed(end),
        confidence: result == null ? "incomplete" : "frame estimate, one observation",
        reason, input_delay_ms: Math.round(delay),
        data: haveData ? {
          count: data.length, ms: Math.round(network), first_start_ms: elapsed(data[0]?.[0])
        } : null,
        long_tasks: haveTasks ? {count: work.length, ms: Math.round(busy)} : null,
        long_frames: supported.includes("long-animation-frame") ? {
          count: frames.filter(inWindow).length, ms: Math.round(covered(frames, startAt, end))
        } : null,
        both_ms: haveData && haveTasks ? Math.round(network + busy - union) : null,
        other_ms: Math.round(end - startAt - union),
        changes: {inside: changes, outside}, sampling_ms: Math.round(overhead * 10) / 10
      };
      requests.length = tasks.length = frames.length = 0;
    }

    function sample() {
      const now = performance.now();
      try {
        if (!region.isConnected || document.hidden) return stop("area or tab lost");
        const el = match(ready, true);
        if (sawFeedback && first == null) first = now;
        sawFeedback = el || (feedback && match(feedback, false));
        // A callback precedes paint. Confirm the same usable result on the next frame.
        if (el && candidate === el) {
          result = performance.now();
          overhead += result - now;
          stop("");
          return;
        }
        candidate = el;
        overhead += performance.now() - now;
        frame = requestAnimationFrame(sample);
      } catch {
        stop("could not check the visible result");
      }
    }

    function hidden() { stop("tab hidden or document replaced"); }
    function begin(e) {
      if (!e.isTrusted || !e.composedPath().includes(control)) return;
      if (event === "pointermove" && e.buttons !== buttons) return;
      window.removeEventListener(event, begin, true);
      try {
        observeInput(e);
      } catch {
        stop("input observation unavailable");
      }
    }

    function observeInput(e) {
      startAt = e.timeStamp;
      const now = performance.now();
      delay = now - startAt;
      if (old || match(ready, true)) return stop("result already usable before input");
      if (feedback && (prior || match(feedback, false))) return stop("feedback preceded input");
      mutations.observe(document, {subtree: true, attributes: true, childList: true, characterData: true});
      observe("resource", entries => {
        for (const r of entries) {
          if (r.startTime >= startAt && ["fetch", "xmlhttprequest"].includes(r.initiatorType))
            requests.push([r.startTime, r.responseEnd]);
        }
      });
      observe("longtask", entries => {
        for (const r of entries) tasks.push([r.startTime, r.startTime + r.duration]);
      });
      observe("long-animation-frame", entries => {
        for (const r of entries) frames.push([r.startTime, r.startTime + r.duration]);
      });
      frame = requestAnimationFrame(sample);
      overhead += performance.now() - now;
    }

    const timer = setTimeout(() => stop(startAt == null ? "target input missing" : "result not observed"), timeoutMs);
    window.addEventListener(event, begin, true);
    document.addEventListener("visibilitychange", hidden);
    window.addEventListener("pagehide", hidden);
    // The caller independently verifies the result as part of the existing walk.
    // Give an immediately verified change two frames, bounded by the same deadline.
    async function read(verified) {
      if (reading) throw Error("This action has already been read");
      reading = true;
      try {
        if (!finished && startAt != null && !document.hidden) {
          await new Promise(resolve => {
            wake = resolve;
            readFrame = requestAnimationFrame(() => { readFrame = requestAnimationFrame(resolve); });
          });
        }
        stop(startAt == null ? "target input missing" : "result not confirmed");
        if (result != null) {
          const valid = verified === true && !document.hidden && match(ready, true) === candidate;
          if (!valid) return {...finished, usable_ms: null, confidence: "incomplete",
            reason: "result lost or not verified"};
        }
        return finished;
      } finally {
        stop("cancelled");
        if (window.walkTiming === read) delete window.walkTiming;
      }
    }
    Object.defineProperty(window, "walkTiming", {configurable: true, value: read});
    return read;
  }

  // In a tab, evaluate this file once, then call beginWalkTiming(spec) before the input.
  if (typeof window !== "undefined") {
    if ("beginWalkTiming" in window) throw Error("Timing helper already installed");
    Object.defineProperty(window, "beginWalkTiming", {configurable: true, value: spec => { arm(spec); }});
  } else {
    // Setup or observation failure must neither skip nor repeat the real step.
    module.exports = async function timed(page, spec, step) {
      const missing = {first_ms: null, usable_ms: null, confidence: "unavailable"};
      let reader, verified = false, record;
      try {
        reader = await page.evaluateHandle(arm, spec);
      } catch {
        record = {...missing, reason: "could not arm this target"};
      }
      try {
        verified = await step();
      } finally {
        if (reader) {
          try {
            record = await reader.evaluate((read, ok) => read(ok), verified === true);
          } catch {
            record = {...missing, reason: "document or observation lost"};
          }
          try {
            await reader.dispose();
          } catch {
            record = {...missing, reason: "browser handle cleanup failed"};
          }
        }
      }
      return record;
    };
  }
})();
