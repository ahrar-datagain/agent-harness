// The same function runs in a preview tab and in a browser controlled by a walk.
(() => {
  function arm({event = "click", buttons, target, area, feedback, ready, timeoutMs}, onExpiry) {
    if ("walkTiming" in window) return "Finish the previous action first";
    if (!Element.prototype.checkVisibility) return "Visibility check unavailable";

    function covered(spans, start, end) {
      let cursor = start, total = 0;
      for (const [from, to] of spans.sort((a, b) => a[0] - b[0])) {
        total += Math.max(0, Math.min(to, end) - Math.max(from, cursor));
        cursor = Math.max(cursor, to);
      }
      return total;
    }

    function onScreenBox(el) {
      if (!(el instanceof Element) || !el.checkVisibility({
        opacityProperty: true, visibilityProperty: true, contentVisibilityAuto: true
      })) return null;
      const r = el.getBoundingClientRect();
      const pending = el instanceof HTMLImageElement && !el.complete;
      const marginX = pending && !r.width ? 1 : 0;
      const marginY = pending && !r.height ? 1 : 0;
      const across = r.left < innerWidth + marginX && r.right > -marginX;
      const down = r.top < innerHeight + marginY && r.bottom > -marginY;
      return across && down ? r : null;
    }

    function visible(el, usable) {
      const r = onScreenBox(el);
      if (!r) return false;
      if (usable && el.closest(':disabled,[inert],[aria-hidden="true"],[aria-disabled="true"],[aria-busy="true"],[role="progressbar"]'))
        return false;
      const left = Math.max(0, r.left), right = Math.min(innerWidth, r.right);
      const top = Math.max(0, r.top), bottom = Math.min(innerHeight, r.bottom);
      return left < right && top < bottom &&
        el.contains(document.elementFromPoint((left + right) / 2, (top + bottom) / 2));
    }

    if (!["click", "pointerdown", "keydown", "beforeinput", "input", "change", "pointermove", "wheel"].includes(event))
      return "Choose the trusted event that starts this action";
    if (event === "pointermove" ? ![0, 1].includes(buttons) : buttons !== undefined)
      return "Only pointer movement needs buttons (0 for a sweep, 1 for a drag)";
    if (!Number.isFinite(timeoutMs) || timeoutMs <= 0 || timeoutMs > 2147483647)
      return "Supply the walk's remaining timeoutMs in milliseconds";
    if ([target, area, ready].some(rule => typeof rule !== "string" || !rule.trim()))
      return "Supply structural selectors for the target, area and result";
    for (const [name, rule] of Object.entries({target, area, ready, feedback})) {
      if (rule === undefined) continue;
      try {
        if (typeof rule !== "string") return "Expected a CSS selector for " + name;
        document.querySelector(rule);
      } catch {
        return "Invalid CSS selector for " + name;
      }
    }
    const control = document.querySelector(target);
    const region = document.querySelector(area);
    if (!control) return "Target missing";
    if (!region) return "Area missing";
    if (document.hidden) return "Tab hidden";
    function match(rule, usable) {
      const el = document.querySelector(rule);
      return visible(el, usable) && (!usable || region.contains(el)) ? el : null;
    }
    // A broken picture is complete too: https://html.spec.whatwg.org/multipage/embedded-content.html#dom-img-complete
    const loaded = image => image.complete && image.naturalWidth > 0;
    function picturesReady(el) {
      if (el instanceof HTMLImageElement) return loaded(el);
      for (const image of el.getElementsByTagName("img")) {
        if (loaded(image)) continue;
        const box = onScreenBox(image);
        if (box && (!image.complete || (box.width && box.height))) return false;
      }
      return true;
    }
    const old = match(ready, true);
    const prior = feedback && match(feedback, false);
    const opaque = "iframe,frame,canvas,embed,object,video";
    const unobservable = "contents of embedded media are not observable";
    let unavailable = "";
    let sawFeedback = false, priorFeedback = false, reading = false;
    let firstMatch, discarded = 0;
    let startAt, first, result, candidate, frame, outsideAtResult, changes = 0, outside = 0;
    let overhead = 0, delay, finished, readFrame, wake;
    const observers = [], requests = [], tasks = [], frames = [];
    const supported = window.PerformanceObserver?.supportedEntryTypes ?? [];
    function observeChanges(records) {
      const now = performance.now();
      const before = changes;
      for (const record of records) {
        if (region.contains(record.target)) changes++;
        else outside++;
      }
      if (changes !== before) {
        if (result != null) discarded++;
        result = candidate = null;
        if (frame == null) frame = requestAnimationFrame(sample);
      }
      overhead += performance.now() - now;
    }
    const mutations = new MutationObserver(observeChanges);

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
      if (reason) result = null;
      cancelAnimationFrame(frame);
      cancelAnimationFrame(readFrame);
      wake?.();
      window.removeEventListener(event, begin, true);
      window.removeEventListener("keydown", nextInput, true);
      window.removeEventListener("pointerdown", nextInput, true);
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
      const incomplete = result == null || first == null;
      finished = {
        first_ms: elapsed(first), usable_ms: elapsed(result), observed_ms: elapsed(end),
        first_match_ms: elapsed(firstMatch), discarded_matches: discarded,
        confidence: incomplete ? "incomplete" : discarded ? "upper bound after changes" : "frame estimate, one observation",
        reason: reason || [
          priorFeedback && "feedback preceded input",
          discarded && "area changed after a match, time may include unrelated work"
        ].filter(Boolean).join(", "),
        input_delay_ms: Math.round(delay),
        data: haveData ? {
          count: data.length, ms: Math.round(network), first_start_ms: elapsed(data[0]?.[0]),
          pending: "unknown"
        } : null,
        long_tasks: haveTasks ? {count: work.length, ms: Math.round(busy)} : null,
        long_frames: supported.includes("long-animation-frame") ? {
          count: frames.filter(inWindow).length, ms: Math.round(covered(frames, startAt, end))
        } : null,
        both_ms: haveData && haveTasks ? Math.round(network + busy - union) : null,
        other_ms: haveData && haveTasks && result != null ? Math.round(end - startAt - union) : null,
        changes: {inside: changes, outside: result == null ? outside : outsideAtResult},
        sampling_ms: Math.round(overhead * 10) / 10
      };
      requests.length = tasks.length = frames.length = 0;
    }

    function sample() {
      frame = null;
      const now = performance.now();
      try {
        if (!region.isConnected || document.hidden) return stop("area or tab lost");
        const found = match(ready, true);
        if (!priorFeedback && sawFeedback && first == null) first = now;
        unavailable = "";
        if (found) {
          if (found.closest(opaque) || found.querySelector(opaque)) unavailable = unobservable;
          else if (!picturesReady(found)) unavailable = "result image has not loaded";
        }
        if (unavailable === unobservable && (first != null || !feedback || priorFeedback))
          return stop(unobservable);
        const el = unavailable ? null : found;
        const cue = feedback && !priorFeedback && first == null && match(feedback, false);
        sawFeedback = el || (cue && (!(cue instanceof HTMLImageElement) || loaded(cue)));
        // This comes before the paint: https://developer.mozilla.org/docs/Web/API/Window/requestAnimationFrame
        if (el && candidate === el) {
          result = performance.now();
          firstMatch ??= result;
          outsideAtResult = outside;
          overhead += result - now;
          return;
        }
        candidate = el;
        overhead += performance.now() - now;
        frame = requestAnimationFrame(sample);
      } catch {
        stop("could not check the visible result");
      }
    }

    function release() {
      clearTimeout(timer);
      if (window.walkTiming === read) delete window.walkTiming;
    }

    function hidden() {
      stop("tab hidden or document replaced");
      release();
    }

    function nextInput(e) {
      if (e.isTrusted) stop("another input preceded verification");
    }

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
      priorFeedback = Boolean(prior || (feedback && match(feedback, false)));
      window.addEventListener("keydown", nextInput, true);
      window.addEventListener("pointerdown", nextInput, true);
      mutations.observe(document, {subtree: true, attributes: true, childList: true, characterData: true});
      observe("resource", entries => {
        for (const r of entries) {
          if (r.startTime >= startAt && ["fetch", "xmlhttprequest", "img"].includes(r.initiatorType))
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

    const timer = setTimeout(() => {
      stop(startAt == null ? "target input missing" : "observation deadline reached");
      release();
      if (typeof onExpiry === "function") onExpiry(finished);
    }, timeoutMs);
    window.addEventListener(event, begin, true);
    document.addEventListener("visibilitychange", hidden);
    window.addEventListener("pagehide", hidden);
    async function read(verified) {
      if (reading) throw Error("This action has already been read");
      reading = true;
      try {
        if (!finished) observeChanges(mutations.takeRecords());
        const verifiedAt = changes;
        if (!finished && startAt != null && result == null && verified === true && !document.hidden) {
          await new Promise(resolve => {
            wake = resolve;
            readFrame = requestAnimationFrame(() => { readFrame = requestAnimationFrame(resolve); });
          });
        }
        if (!finished) {
          observeChanges(mutations.takeRecords());
          if (startAt == null) stop("target input missing");
          else if (verified !== true) stop("result not verified");
          else if (changes !== verifiedAt) stop("area changed after verification");
          else if (unavailable) stop(unavailable);
          else if (result == null || document.hidden || match(ready, true) !== candidate)
            stop("result lost or not confirmed");
          else if (!picturesReady(candidate)) stop("result image has not loaded");
          else stop("");
        }
        return finished;
      } finally {
        stop("cancelled");
        release();
      }
    }
    Object.defineProperty(window, "walkTiming", {configurable: true, value: read});
    return read;
  }

  if (typeof window !== "undefined") {
    if ("beginWalkTiming" in window) throw Error("Timing helper already installed");
    function beginWalkTiming(spec) {
      beginWalkTiming.partial = null;
      const outcome = arm(spec, record => { beginWalkTiming.partial = record; });
      if (typeof outcome === "string") throw Error(outcome);
    }
    Object.defineProperty(window, "beginWalkTiming", {configurable: true, value: beginWalkTiming});
    return;
  }

  async function timed(page, spec, step) {
    const missing = reason => ({first_ms: null, usable_ms: null, confidence: "unavailable", reason});
    if (typeof setTimeout !== "function" || typeof clearTimeout !== "function") {
      await step();
      return missing("driver timers unavailable, use the page helper");
    }
    const budget = spec?.timeoutMs;
    if (!Number.isFinite(budget) || budget <= 0 || budget > 2147483647) {
      await step();
      return missing("Supply the walk's remaining timeoutMs in milliseconds");
    }
    let timer, handle, collection, partial, expired = false;
    const deadline = new Promise(resolve => {
      timer = setTimeout(() => {
        expired = true;
        if (handle && !collection) {
          collection = collect(handle, false).then(value => {
            partial = {...value, reason: "observation deadline reached"};
          });
        }
        resolve(null);
      }, budget);
    });
    async function prepare() {
      try {
        const handle = await page.evaluateHandle(arm, spec);
        if (!expired) return handle;
        await handle.dispose();
      } catch {
        return null;
      }
    }
    async function collect(handle, verified) {
      try {
        try {
          const value = await handle.evaluate((read, ok) =>
            typeof read === "string" ? read : read(ok), verified === true);
          return typeof value === "string" ? missing(value) : value;
        } finally {
          await handle.dispose();
        }
      } catch {
        return missing("document or observation lost");
      }
    }
    try {
      handle = await Promise.race([deadline, prepare()]);
      let verified = false, record;
      try {
        verified = await step();
      } finally {
        if (handle && !expired) {
          collection = collect(handle, verified);
          record = await Promise.race([deadline, collection]);
        }
      }
      return record ?? partial ?? missing(expired ? "observation deadline reached" : "could not reach this document");
    } finally {
      clearTimeout(timer);
    }
  }
  if (typeof module !== "undefined") module.exports = timed;
  return timed;
})();
