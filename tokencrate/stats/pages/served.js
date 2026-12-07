(function () {
  "use strict";
  // The served page's live parts: the status line, the Now row, the History
  // band's range and state, and the Usage band refreshed in place. Numbers
  // come from the stats server's /history, which carries numbers and
  // profile names only; nothing reloads the page, and nothing is polled
  // while the page is hidden.
  var script = document.currentScript;
  if (!script || typeof fetch !== "function") { return; }
  var collector = script.getAttribute("data-collector") === "1";
  var device = script.getAttribute("data-device") || "";
  var defaultRange = script.getAttribute("data-default-range");
  var USAGE_EVERY = Number(script.getAttribute("data-usage")) || 60000;
  // The collector's pace (s), the Now row's window (s), how long without a
  // sample means the model server stopped (s), and the reading paces (ms).
  var SAMPLE = 5;
  var WINDOW = 60;
  var STALE = 6 * SAMPLE;
  var NOW_EVERY = SAMPLE * 1000;
  var HISTORY_EVERY = 60000;
  var LONGEST_WAIT = 60000;
  var SLOW = 1000;

  function byId(id) { return document.getElementById(id); }
  var status = byId("status");
  var statusText = byId("status-text");
  var announcer = byId("announce");
  var cells = byId("now-cells");
  var nowNotice = byId("now-notice");
  var historyBand = byId("history");
  var historyLink = byId("history-link");
  var rangeControl = byId("range");
  var historyScope = byId("history-scope");
  var historySummary = byId("history-summary");
  var historyGpu = byId("history-gpu");
  var historyNotice = byId("history-notice");
  var select = byId("range-select");
  var radios = Array.prototype.slice.call(document.querySelectorAll('#range input[name="range"]'));
  var LABELS = {};
  radios.forEach(function (radio) { LABELS[radio.value] = radio.parentNode.textContent.trim(); });
  var range = (radios.filter(function (radio) { return radio.checked; })[0] || {}).value || defaultRange;

  // -- Words -----------------------------------------------------------------

  function clock(t) {
    return new Date(t * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
  }
  // A time today, or with its date.
  function when(t) {
    var date = new Date(t * 1000);
    if (date.toDateString() === new Date().toDateString()) { return clock(t); }
    return date.toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
  }
  function ago(seconds) {
    seconds = Math.max(0, Math.round(seconds));
    if (seconds < 60) { return seconds + " s ago"; }
    if (seconds < 3600) { return Math.round(seconds / 60) + " min ago"; }
    if (seconds < 172800) { return Math.round(seconds / 3600) + " h ago"; }
    return Math.round(seconds / 86400) + " d ago";
  }
  function number(value, digits) {
    return value.toLocaleString(undefined, { minimumFractionDigits: digits, maximumFractionDigits: digits });
  }
  function pointsText(bucket) {
    if (bucket % 3600 === 0) { return bucket / 3600 + "-h points"; }
    if (bucket % 60 === 0) { return bucket / 60 + "-min points"; }
    return bucket + "-s points";
  }

  // Text as nodes: a string, or [tag, text] for <b>, <code>, <small>.
  function fill(node, parts) {
    while (node.firstChild) { node.removeChild(node.firstChild); }
    parts.forEach(function (part) {
      if (typeof part === "string") { node.appendChild(document.createTextNode(part)); return; }
      var element = document.createElement(part[0]);
      element.textContent = part[1];
      node.appendChild(element);
    });
  }
  function notice(node, title, parts, action) {
    while (node.firstChild) { node.removeChild(node.firstChild); }
    var head = document.createElement("b");
    head.textContent = title;
    node.appendChild(head);
    if (parts.length) {
      var body = document.createElement("p");
      fill(body, parts);
      node.appendChild(body);
    }
    if (action) { node.appendChild(action); }
    node.hidden = false;
  }

  var statusState = null;
  function setStatus(state, parts) {
    status.setAttribute("data-state", state);
    fill(statusText, parts);
    // The line is read out when its state changes, not with every age tick.
    if (state !== statusState) {
      statusState = state;
      announcer.textContent = statusText.textContent;
    }
  }

  // -- Reading ---------------------------------------------------------------

  function get(url) {
    return fetch(url, { cache: "no-store", credentials: "omit" }).then(function (response) {
      if (response.ok) { return response.json(); }
      return response.text().then(function (text) {
        var error = new Error(text);
        error.status = response.status;
        error.reason = text.trim().slice(0, 200) || "the stats server answered " + response.status;
        throw error;
      });
    });
  }

  // A task run again `delay()` ms after it settles, while the page is
  // visible; `now()` runs it at once, or right after the run in flight. A
  // throw in the task shows the error state and the loop goes on.
  function loop(task, delay) {
    var timer = null, busy = false, again = false;
    function settled() {
      busy = false;
      if (again) { again = false; run(); }
      else if (!document.hidden) { timer = setTimeout(run, delay()); }
    }
    function run() {
      timer = null;
      if (busy) { again = true; return; }
      if (document.hidden) { return; }
      busy = true;
      Promise.resolve().then(task).then(settled, function (error) {
        if (window.console) { window.console.error(error); }
        failed("Could not show the numbers: " + ((error && error.message) || String(error)));
        settled();
      });
    }
    return {
      now: function () { if (timer !== null) { clearTimeout(timer); timer = null; } run(); },
      wake: function () { if (timer === null && !busy) { run(); } }
    };
  }

  var gone = false;
  var nowWait = NOW_EVERY;
  function serverGone() {
    gone = true;
    nowWait = Math.min(LONGEST_WAIT, nowWait * 2);
    setStatus("gone", ["Stats page stopped · restart ", ["code", "bash bin/tokencrate stats --serve"],
      "; the last numbers stay"]);
  }
  // An error with a Retry button, in the History band, or in the Now band
  // while History is hidden. Retry hands focus to the band's heading; a
  // notice drawn again over a focused Retry keeps the focus on it.
  function failed(title) {
    var target = historyShown ? historyNotice : nowNotice;
    var focused = target.contains(document.activeElement);
    var retry = document.createElement("button");
    retry.type = "button";
    retry.className = "action";
    retry.textContent = "Retry";
    retry.addEventListener("click", function () {
      target.hidden = true;
      target.closest("section").querySelector("h2").focus();
      nowLoop.now();
      historyLoop.now();
    });
    notice(target, title, [], retry);
    if (focused) { retry.focus(); }
  }
  function readFailed(error) {
    if (!error || !error.status) { serverGone(); return; }
    failed("Could not read the metrics files: " + error.reason);
  }

  // -- Now -------------------------------------------------------------------

  // The Now row's speed: llama.cpp's speed gauge over the window, each
  // 5-s bucket weighted by the tokens it counted. The one place the speed
  // source is chosen.
  function windowSpeed(series, kind) {
    var speeds = series[kind];
    var weights = series[kind === "generation" ? "generated_tokens" : "prompt_tokens"];
    var sum = 0, weight = 0;
    for (var i = 0; i < speeds.length; i += 1) {
      if (typeof speeds[i] === "number" && weights[i] > 0) {
        sum += speeds[i] * weights[i];
        weight += weights[i];
      }
    }
    return weight ? sum / weight : null;
  }

  // The profile the newest sample saw loaded: a span that goes on past it.
  function loadedProfile(data) {
    var span = data.profiles[data.profiles.length - 1];
    return span && (span[1] > data.newest_t || span[1] >= data.to) ? span[2] : null;
  }

  function filledIndexes(data) {
    var filled = [];
    data.series.up.forEach(function (up, index) { if (up !== null) { filled.push(index); } });
    return filled;
  }

  var lastGpu = null;
  function gpuParts(series, index) {
    var used = series.gpu_memory_mib[index], total = series.gpu_memory_total_mib[index];
    if (typeof used !== "number") { return null; }
    var parts = [number(used / 1024, 1)];
    if (typeof total === "number" && total > 0) { parts.push(["small", "of " + number(total / 1024, 1) + " GiB"]); }
    else { parts.push(["small", "GiB"]); }
    return { parts: parts, share: typeof total === "number" && total > 0 ? Math.min(100, 100 * used / total) : 0 };
  }

  function setCell(name, parts, note, share) {
    var cell = cells.querySelector('[data-cell="' + name + '"]');
    if (!cell) { return; }
    fill(cell.querySelector(".value"), parts);
    cell.querySelector(".note").textContent = note;
    var meter = cell.querySelector(".meter i");
    if (meter) { meter.style.setProperty("--fill", (share || 0).toFixed(1) + "%"); }
  }

  function renderCells(data, last) {
    var series = data.series;
    var generation = windowSpeed(series, "generation");
    setCell("generation", [generation === null ? "–" : number(generation, 1)],
      generation === null ? "no request finished in the last 60 s" : "60 s average while a request ran");
    var prompt = windowSpeed(series, "prompt");
    setCell("prompt", [prompt === null ? "–" : number(prompt, 0)],
      prompt === null ? "no request finished in the last 60 s" : "60 s average while a request ran");
    var running = series.running[last], queued = series.queued[last];
    var most = Math.max.apply(null, series.queued.map(function (value) { return value || 0; }));
    if (typeof running === "number") {
      setCell("requests", [String(running), ["small", "running"], "· " + (queued || 0), ["small", "queued"]],
        most > 0 ? "up to " + most + " queued in the last 60 s" : "none queued in the last 60 s");
    } else {
      setCell("requests", ["–"], "the newest sample has no request counts");
    }
    var gpu = gpuParts(series, last);
    if (gpu) { setCell("gpu", gpu.parts, "in use", gpu.share); }
    else {
      setCell("gpu", ["–"], lastGpu !== null ? "GPU query failed since " + when(lastGpu) : "GPU query failed", 0);
    }
    cells.removeAttribute("aria-busy");
  }

  function noteGpu(data) {
    data.series.gpu_memory_mib.forEach(function (value, index) {
      if (typeof value === "number") { lastGpu = Math.max(lastGpu || 0, data.t[index] + data.bucket_s); }
    });
  }

  var historyShown = true;
  function showHistory(shown) {
    if (shown === historyShown) { return; }
    historyShown = shown;
    historyBand.hidden = historyLink.hidden = rangeControl.hidden = !shown;
    if (shown) { historyLoop.now(); }
  }

  // The first sample after a gap the Now window shows, at the window's
  // 5-s resolution; the History line names it too when it falls in the
  // range's first filled point, so both say the same time.
  var firstSample = null;
  function noteFirst(data, filled) {
    var first = filled.length && filled[0] > 0 ? data.t[filled[0]] : null;
    if (first === null || first === firstSample) { return; }
    firstSample = first;
    if (lastHistory) { historyLine(lastHistory.data, lastHistory.asked); }
  }

  var UP = ["code", "bash bin/tokencrate up"];
  function renderNow(data) {
    noteGpu(data);
    var newest = data.newest_t;
    var filled = filledIndexes(data);
    noteFirst(data, filled);
    var last = filled.length ? filled[filled.length - 1] : -1;
    var age = newest === null ? null : data.to - newest;
    var profile = loadedProfile(data);
    var kind;
    if (newest === null) { kind = collector ? "waiting" : "off"; }
    else if (age > STALE || last < 0) { kind = collector ? "stopped" : "off"; }
    else if (!data.series.up[last]) { kind = "down"; }
    else if (!profile) { kind = "idle"; }
    else if (filled.length < 2) { kind = "first"; }
    else { kind = "normal"; }
    showHistory(newest !== null);
    cells.hidden = kind !== "normal";
    nowNotice.hidden = kind === "normal";
    var since = newest === null ? "" : " · newest sample " + ago(age);
    if (kind === "normal") {
      setStatus("normal", [["b", profile], " loaded" + since]);
      renderCells(data, last);
    } else if (kind === "off") {
      setStatus("off", ["Metrics collector off · usage report only" + (newest === null ? "" : " · newest sample " + when(newest))]);
      notice(nowNotice, "Live numbers and history are off.", [
        "The metrics collector in the model container records them while ", ["code", ".env"], " sets ",
        ["code", "LLM_DASHBOARD=true"], ". Set it, then run ", ["code", "bash bin/tokencrate down"], " and ", UP,
        ". The usage report below works without it."
      ]);
    } else if (kind === "waiting") {
      setStatus("waiting", ["Metrics collector on · no sample yet"]);
      notice(nowNotice, "No sample yet.", [
        "The collector starts with the model server and writes a sample every 5 s; the first numbers appear after two. ",
        "If none arrive, ", UP, " starts the model server."
      ]);
    } else if (kind === "stopped") {
      setStatus("stopped", ["Model server stopped · newest sample " + when(newest) + ", " + ago(age)]);
      notice(nowNotice, "No sample since " + when(newest) + " (" + ago(age) + ").", [
        "The model server is stopped, and the collector with it. ", UP,
        " starts both; the history up to " + when(newest) + " stays below."
      ]);
    } else if (kind === "down") {
      setStatus("down", ["Model server not answering" + since]);
      notice(nowNotice, "The model server does not answer.", [
        "The collector runs, but the router does not answer ", ["code", "/models"], "; it may still be starting. ",
        ["code", "bash bin/tokencrate logs"], " shows why."
      ]);
    } else if (kind === "idle") {
      setStatus("idle", ["No profile loaded" + since]);
      var gpu = gpuParts(data.series, last);
      notice(nowNotice, "No profile loaded.", [
        "The model server answers and holds no profile; the first request an agent sends loads one."
      ].concat(gpu ? [" GPU memory in use: " + gpu.parts[0] + " " + gpu.parts[1][1] + "."] : []));
    } else {
      setStatus("first", [["b", profile], " loaded · collecting since " + clock(data.t[filled[0]])]);
      notice(nowNotice, "Collecting since " + clock(data.t[filled[0]]) + ".", [
        "The first numbers appear after two samples (10 s); history fills as samples arrive."
      ]);
    }
  }

  var nowLoop = loop(function () {
    return get("/history?since=" + (Math.floor(Date.now() / 1000) - WINDOW)).then(function (data) {
      nowWait = NOW_EVERY;
      var back = gone;
      gone = false;
      renderNow(data);
      if (back) { historyLoop.now(); usageLoop.now(); }
    }, readFailed);
  }, function () { return nowWait; });

  // -- History ---------------------------------------------------------------

  var lastHistory = null;
  function historyLine(data, asked) {
    var filled = filledIndexes(data);
    if (!filled.length) {
      historySummary.textContent = data.newest_t === null ? "No samples yet."
        : "No samples in the last " + LABELS[asked] + "; the newest is from " + when(data.newest_t) + ".";
    } else if (filled[0] > 0) {
      var start = data.t[filled[0]];
      if (firstSample !== null && firstSample >= start && firstSample < start + data.bucket_s) { start = firstSample; }
      historySummary.textContent = "Samples in this range start " + when(start)
        + "; the range before that is empty, not zero.";
    } else {
      historySummary.textContent = "Samples cover " + Math.round(100 * data.coverage) + " % of the last "
        + LABELS[asked] + ".";
    }
  }
  function renderHistory(data, asked) {
    noteGpu(data);
    historyScope.textContent = "last " + LABELS[asked] + " · " + pointsText(data.bucket_s);
    lastHistory = { data: data, asked: asked };
    historyLine(data, asked);
    historyGpu.hidden = data.gpu || device === "nvidia";
    fill(historyGpu, ["No GPU charts: GPU memory and power come from ", ["code", "nvidia-smi"],
      ", and this host's model service runs on ", ["code", device || "no GPU"], "."]);
  }

  var historyLoop = loop(function () {
    if (!historyShown) { return Promise.resolve(); }
    var asked = range;
    var slow = setTimeout(function () {
      historyBand.setAttribute("aria-busy", "true");
      historySummary.textContent = "Reading " + LABELS[asked] + " of samples…";
    }, SLOW);
    function done() {
      clearTimeout(slow);
      historyBand.removeAttribute("aria-busy");
    }
    return get("/history?range=" + encodeURIComponent(asked)).then(function (data) {
      if (asked !== range) { return; }
      historyNotice.hidden = true;
      renderHistory(data, asked);
    }, readFailed).then(done, function (error) { done(); throw error; });
  }, function () { return HISTORY_EVERY; });

  function choose(value) {
    if (!LABELS[value] || value === range) { return; }
    range = value;
    radios.forEach(function (radio) { radio.checked = radio.value === value; });
    select.value = value;
    var url = new URL(window.location.href);
    if (value === defaultRange) { url.searchParams.delete("range"); } else { url.searchParams.set("range", value); }
    window.history.replaceState(null, "", url);
    historyLoop.now();
  }
  radios.forEach(function (radio) { radio.addEventListener("change", function () { choose(radio.value); }); });
  select.addEventListener("change", function () { choose(select.value); });

  // -- Usage -----------------------------------------------------------------

  function regionName(node) {
    var region = node.closest(".scroll");
    return region ? region.getAttribute("aria-label") : null;
  }
  function swapUsage(fresh) {
    var verdict = byId("verdict"), nextVerdict = fresh.getElementById("verdict");
    if (verdict && nextVerdict && verdict.outerHTML !== nextVerdict.outerHTML) {
      verdict.replaceWith(document.importNode(nextVerdict, true));
    }
    var band = byId("usage"), next = fresh.getElementById("usage");
    if (!band || !next) { return; }
    // The server keys the band by its content without the read time: an
    // equal key leaves the reader's sort, scroll, focus, and chart cursor
    // alone.
    var key = next.getAttribute("data-key");
    if (key && key === band.getAttribute("data-key")) {
      var readAt = band.querySelector(".read-at"), nextReadAt = next.querySelector(".read-at");
      if (readAt && nextReadAt) { readAt.textContent = nextReadAt.textContent; }
      return;
    }
    band.setAttribute("data-key", key || "");
    var sorts = Array.prototype.map.call(band.querySelectorAll("thead th[aria-sort]"), function (th) {
      return [regionName(th), th.cellIndex, th.getAttribute("aria-sort") === "ascending"];
    });
    var scrolls = {};
    Array.prototype.forEach.call(band.querySelectorAll(".scroll"), function (region) {
      scrolls[region.getAttribute("aria-label")] = region.scrollLeft;
    });
    var stops = "a[href], button, [tabindex]";
    var focused = Array.prototype.indexOf.call(band.querySelectorAll(stops), document.activeElement);
    band.innerHTML = next.innerHTML;
    window.TokenCrateStats.mount();
    Array.prototype.forEach.call(band.querySelectorAll(".scroll"), function (region) {
      var name = region.getAttribute("aria-label");
      var sorted = sorts.filter(function (entry) { return entry[0] === name; })[0];
      var th = sorted && region.querySelectorAll("thead th")[sorted[1]];
      if (th) { window.TokenCrateStats.sort(th, sorted[2]); }
      if (scrolls[name]) { region.scrollLeft = scrolls[name]; }
    });
    var again = focused >= 0 ? band.querySelectorAll(stops)[focused] : null;
    if (again) { again.focus({ preventScroll: true }); }
  }

  var usageLoop = loop(function () {
    return fetch(window.location.pathname + window.location.search, { cache: "no-store", credentials: "omit" })
      .then(function (response) {
        if (!response.ok) { throw new Error(String(response.status)); }
        return response.text();
      })
      .then(function (text) { swapUsage(new DOMParser().parseFromString(text, "text/html")); })
      // The status line says when the server is gone; the last report stays.
      .catch(function () { return null; });
  }, function () { return USAGE_EVERY; });

  // -- Start -----------------------------------------------------------------

  nowLoop.now();
  historyLoop.now();
  setTimeout(usageLoop.now, USAGE_EVERY);
  document.addEventListener("visibilitychange", function () {
    if (document.hidden) { return; }
    nowLoop.wake();
    historyLoop.wake();
    usageLoop.wake();
  });
})();
