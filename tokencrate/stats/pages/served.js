(function () {
  "use strict";
  // The served page's live parts: the status line, the Now row, the History
  // band (range, zoom, charts, profile band, and table), and the Usage band
  // refreshed in place. Numbers
  // come from the stats server's /history, which carries numbers and
  // profile names only; nothing reloads the page, and nothing is polled
  // while the page is hidden.
  var script = document.currentScript;
  if (!script || typeof fetch !== "function") { return; }
  var collector = script.getAttribute("data-collector") === "1";
  var device = script.getAttribute("data-device") || "";
  var defaultRange = script.getAttribute("data-default-range");
  var USAGE_EVERY = Number(script.getAttribute("data-usage")) || 60000;
  // The rendered profiles that draft with MTP: only they show the Now
  // row's draft acceptance.
  var MTP = (script.getAttribute("data-mtp") || "").split(" ").filter(Boolean);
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
  // throw in the task shows the error state and the loop goes on; the
  // loop's next good run takes its notice away.
  function loop(name, task, delay) {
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
        // The status line would otherwise keep its last age ticking still.
        if (name === "now") { setStatus("error", ["Stats page error · the numbers below may be old"]); }
        failed("Could not show the numbers: " + ((error && error.message) || String(error)), name);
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
  // while History is hidden, owned by the loop that failed. Retry hands
  // focus to the band's heading; a notice drawn again over a focused Retry
  // keeps the focus on it.
  var noticeOwner = null, noticeTarget = null;
  function failed(title, owner) {
    var target = historyShown ? historyNotice : nowNotice;
    noticeOwner = owner;
    noticeTarget = target;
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
  function readFailed(error, owner) {
    if (!error || !error.status) { serverGone(); return; }
    failed("Could not read the metrics files: " + error.reason, owner);
  }
  // A loop that ran well takes its own notice away.
  function cleared(owner) {
    if (noticeOwner !== owner) { return; }
    noticeOwner = null;
    if (!noticeTarget || noticeTarget.hidden) { return; }
    var focused = noticeTarget.contains(document.activeElement);
    noticeTarget.hidden = true;
    if (focused) { noticeTarget.closest("section").querySelector("h2").focus(); }
  }

  // -- Now -------------------------------------------------------------------

  // The Now row's speed: the window's tokens over llama.cpp's busy seconds
  // (each bucket's busy seconds are its tokens over its `*_busy` speed),
  // the source the History charts use too. A bucket with too little busy
  // time for a speed (null `*_busy`, under 0.1 s) is left out.
  function windowSpeed(series, kind) {
    var speeds = series[kind + "_busy"];
    var counts = series[kind === "generation" ? "generated_tokens" : "prompt_tokens"];
    var tokens = 0, seconds = 0;
    for (var i = 0; i < speeds.length; i += 1) {
      if (speeds[i] > 0 && counts[i] > 0) {
        tokens += counts[i];
        seconds += counts[i] / speeds[i];
      }
    }
    return seconds ? tokens / seconds : null;
  }

  // The note under a Now speed that has no value.
  function noSpeedNote(series, kind) {
    var counts = series[kind === "generation" ? "generated_tokens" : "prompt_tokens"];
    return counts.some(function (count) { return count > 0; })
      ? "only requests too short to time (under 0.1 s)"
      : "no request finished in the last 60 s";
  }

  function loadedProfile(data) { return data.newest_profile; }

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

  // The share of drafted tokens the model accepted, as a percentage.
  function acceptanceText(value) { return value === null ? "–" : number(100 * value, 0) + " %"; }

  function renderCells(data, last, profile) {
    var series = data.series;
    var generation = windowSpeed(series, "generation");
    setCell("generation", [generation === null ? "–" : number(generation, 1)],
      generation === null ? noSpeedNote(series, "generation") : "60 s average while a request ran");
    var prompt = windowSpeed(series, "prompt");
    setCell("prompt", [prompt === null ? "–" : number(prompt, 0)],
      prompt === null ? noSpeedNote(series, "prompt") : "60 s average while a request ran");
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
    var drafts = cells.querySelector('[data-cell="acceptance"]');
    drafts.hidden = MTP.indexOf(profile) < 0;
    if (!drafts.hidden) {
      // The window's accepted over drafted tokens, as the server counted
      // them for this profile.
      var row = data.profile_table.filter(function (item) { return item.name === profile; })[0];
      var accepted = row ? row.draft_acceptance : null;
      setCell("acceptance", [acceptanceText(accepted)],
        accepted === null ? "nothing drafted in the last 60 s" : "of drafted tokens, last 60 s");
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
    if (lastHistory) { historyLine(lastHistory.data, lastHistory.scope); }
  }

  // The verdict is the server's, read with the Usage band. When the Now
  // band sees another state than the one the verdict judged (`down`,
  // `none`, or `profile:<name>`: an `up`, a switch, a `down`), the page is
  // read again at once, not at the next Usage read; once per change, so a
  // server that keeps disagreeing is not asked every 5 s.
  var askedFor = null;
  function judgeAgain(kind, profile) {
    var seen = kind === "normal" || kind === "first" ? "profile:" + profile :
      kind === "idle" ? "none" : kind === "down" || kind === "starting" || kind === "stopped" ? "down" : null;
    var verdict = byId("verdict");
    if (seen === null || !verdict || seen === verdict.getAttribute("data-judged")) { askedFor = null; return; }
    if (seen === askedFor) { return; }
    askedFor = seen;
    usageLoop.now();
  }

  // Whether the router has not answered since the collector's samples in
  // the window began: none of the newest stretch of samples is up, and the
  // stretch starts after a gap (a one-bucket hole is a late sample).
  function startedDown(data, filled) {
    for (var i = filled.length - 1; i >= 0; i -= 1) {
      if (data.series.up[filled[i]]) { return false; }
      if (i > 0 && filled[i] - filled[i - 1] > 2) { return true; }
    }
    return filled[0] > 1;
  }

  // The Now band's state from the window's samples: waiting, off,
  // stopped, starting, down, idle, first, or normal. With the collector
  // switched off, the newest sample is the last one it wrote before
  // `down`, however young, unless it is newer than the one the page first
  // read (`moved`): then a collector runs after all.
  function nowKind(data, filled, moved) {
    var newest = data.newest_t;
    var last = filled.length ? filled[filled.length - 1] : -1;
    if (newest === null) { return collector ? "waiting" : "off"; }
    if ((!collector && !moved) || data.to - newest > STALE || last < 0) { return collector ? "stopped" : "off"; }
    if (!data.series.up[last]) { return startedDown(data, filled) ? "starting" : "down"; }
    if (!loadedProfile(data)) { return "idle"; }
    return filled.length < 2 ? "first" : "normal";
  }

  var UP = ["code", "bash bin/tokencrate up"];
  var LOGS = ["code", "bash bin/tokencrate logs"];
  var firstNewest;
  function renderNow(data) {
    noteGpu(data);
    var newest = data.newest_t;
    if (firstNewest === undefined) { firstNewest = newest; }
    var filled = filledIndexes(data);
    noteFirst(data, filled);
    var last = filled.length ? filled[filled.length - 1] : -1;
    var age = newest === null ? null : data.to - newest;
    var profile = loadedProfile(data);
    var kind = nowKind(data, filled, newest !== firstNewest);
    showHistory(newest !== null);
    cells.hidden = kind !== "normal";
    nowNotice.hidden = kind === "normal";
    var since = newest === null ? "" : " · newest sample " + ago(age);
    if (kind === "normal") {
      setStatus("normal", [["b", profile], " loaded" + since]);
      renderCells(data, last, profile);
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
    } else if (kind === "starting") {
      setStatus("starting", ["Model server starting" + since]);
      notice(nowNotice, "The model server is starting.", [
        "The collector runs; the router does not answer ", ["code", "/models"],
        " yet. The numbers appear once it does; ", LOGS, " shows its progress."
      ]);
    } else if (kind === "down") {
      setStatus("down", ["Model server not answering" + since]);
      notice(nowNotice, "The model server does not answer.", [
        "The collector runs, but the router does not answer ", ["code", "/models"], "; it may still be starting. ",
        LOGS, " shows why."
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
    judgeAgain(kind, profile);
  }

  var nowLoop = loop("now", function () {
    return get("/history?since=" + (Math.floor(Date.now() / 1000) - WINDOW)).then(function (data) {
      nowWait = NOW_EVERY;
      var back = gone;
      gone = false;
      renderNow(data);
      cleared("now");
      if (back) { historyLoop.now(); usageLoop.now(); }
    }, function (error) { readFailed(error, "now"); });
  }, function () { return nowWait; });

  // -- History ---------------------------------------------------------------

  var chartsBox = byId("history-charts");
  var plotsGroup = byId("history-plots");
  var readout = byId("history-readout");
  var profileBand = byId("profile-band");
  var profileTable = byId("profile-table");
  var takeawayLine = byId("history-takeaway");
  var customButton = byId("range-custom");
  // A zoom ({from, to}, Unix seconds) while the range control shows
  // `Custom … ×`; the narrowest one the page asks for (s).
  var zoom = null;
  var NARROWEST = 60;

  function hourMinute(t) {
    return new Date(t * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  }
  function windowText(from, to) {
    var sameDay = new Date(from * 1000).toDateString() === new Date(to * 1000).toDateString();
    var today = new Date(to * 1000).toDateString() === new Date().toDateString();
    if (sameDay && today) { return hourMinute(from) + "–" + hourMinute(to); }
    var day = { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" };
    return new Date(from * 1000).toLocaleString([], day) + "–"
      + (sameDay ? hourMinute(to) : new Date(to * 1000).toLocaleString([], day));
  }
  function duration(seconds) {
    if (seconds < 60) { return Math.round(seconds) + " s"; }
    var total = Math.round(seconds / 60);
    if (total < 60) { return total + " min"; }
    var hours = Math.floor(total / 60), minutes = total % 60;
    return hours + " h" + (minutes ? " " + minutes + " min" : "");
  }
  // What the band's lines name: the preset ("the last 6 h") or the zoom.
  function scopeText() { return zoom ? "this range" : "the last " + LABELS[range]; }

  var lastHistory = null;
  function historyLine(data, scope) {
    var filled = filledIndexes(data);
    if (!filled.length) {
      historySummary.textContent = data.newest_t === null ? "No samples yet."
        : "No samples in " + scope + "; the newest is from " + when(data.newest_t) + ".";
    } else if (filled[0] > 0) {
      var start = data.t[filled[0]];
      if (firstSample !== null && firstSample >= start && firstSample < start + data.bucket_s) { start = firstSample; }
      historySummary.textContent = "Samples in this range start " + when(start)
        + "; the range before that is empty, not zero.";
    } else {
      historySummary.textContent = "Samples cover " + Math.round(100 * data.coverage) + " % of " + scope + ".";
    }
  }

  // The five charts: which series each draws (key, label, color token,
  // dash, step), a factor for the axis unit, and the readout's digits.
  var SPECS = {
    generation: { series: [["generation_busy", "generation", "series", null, false]], digits: 1 },
    prompt: { series: [["prompt_busy", "prompt", "series", null, false]], digits: 0 },
    requests: { series: [["running", "running", "series", null, true], ["queued", "queued", "series2", [4, 3], true]],
      digits: 0, whole: true },
    memory: { series: [["gpu_memory_mib", "in use", "series", null, false],
      ["gpu_memory_total_mib", "installed", "muted", [6, 4], false]], factor: 1 / 1024, digits: 1 },
    power: { series: [["gpu_power_w", "power", "series", null, false]], digits: 0 }
  };
  var AXIS_FONT = '12px system-ui, -apple-system, "Segoe UI", sans-serif';
  // The y axis is as wide on every chart, so the plots and the profile band
  // share one x position for each time.
  var Y_AXIS = 52;
  // The time axis under the last chart: two lines where a day begins.
  var X_AXIS = 42;
  var compact = new Intl.NumberFormat(undefined, { notation: "compact", maximumFractionDigits: 1 });
  var charts = [];
  var shown = null;
  var held = null;

  // Colors resolve to literals: a canvas keeps what it was drawn with, so a
  // scheme change or printing builds the charts again.
  function palette(forPrint) {
    var style = getComputedStyle(document.documentElement);
    function token(name) { return style.getPropertyValue(name + (forPrint ? "-light" : "")).trim(); }
    return { series: token("--series-1"), series2: token("--series-2"), grid: token("--grid"),
      axis: token("--axis"), muted: token("--muted"), surface: token("--surface") };
  }

  // Diagonal lines: the fill of a stretch without samples.
  function hatch(ctx, color) {
    var ratio = window.devicePixelRatio || 1, size = Math.round(8 * ratio);
    var tile = document.createElement("canvas");
    tile.width = tile.height = size;
    var pen = tile.getContext("2d");
    pen.strokeStyle = color;
    pen.lineWidth = 1.5 * ratio;
    pen.beginPath();
    [[0, size, size, 0], [-size / 2, size / 2, size / 2, -size / 2], [size / 2, 1.5 * size, 1.5 * size, size / 2]]
      .forEach(function (line) { pen.moveTo(line[0], line[1]); pen.lineTo(line[2], line[3]); });
    pen.stroke();
    return ctx.createPattern(tile, "repeat");
  }

  // Runs of buckets with (or without) samples, as [first index, last index].
  function runs(data, withSamples) {
    var found = [], start = null;
    for (var i = 0; i <= data.t.length; i += 1) {
      var match = i < data.t.length && (data.series.up[i] !== null) === withSamples;
      if (match && start === null) { start = i; }
      if (!match && start !== null) { found.push([start, i - 1]); start = null; }
    }
    return found;
  }

  function drawGaps(u) {
    if (!shown || !u.hatchFill) { return; }
    var ctx = u.ctx, box = u.bbox;
    ctx.save();
    ctx.beginPath();
    ctx.rect(box.left, box.top, box.width, box.height);
    ctx.clip();
    ctx.fillStyle = u.hatchFill;
    runs(shown, false).forEach(function (run) {
      var left = u.valToPos(shown.t[run[0]], "x", true);
      var right = u.valToPos(shown.t[run[1]] + shown.bucket_s, "x", true);
      ctx.fillRect(left, box.top, right - left, box.height);
    });
    ctx.restore();
  }

  // The y labels: the smallest round step that reaches the largest value
  // in at most `intervals` steps from zero, and the label at or above it.
  // A count gets whole steps, any other value at most one decimal (the
  // labels' format): 2.5 times a power of ten is a step from 25 for counts
  // and from 2.5 otherwise.
  function yAxis(max, whole, intervals) {
    var top = max > 0 ? max : 1;
    for (var power = Math.floor(Math.log10(top / intervals)) - 1; ; power += 1) {
      var steps = [1, 2, 2.5, 5].map(function (factor) { return Number((factor * Math.pow(10, power)).toPrecision(12)); });
      for (var i = 0; i < steps.length; i += 1) {
        var step = steps[i], scaled = step * (whole ? 1 : 10);
        if (Math.abs(scaled - Math.round(scaled)) > 1e-9 || step * intervals < top) { continue; }
        return { step: step, top: Number((Math.ceil(top / step - 1e-9) * step).toPrecision(12)) };
      }
    }
  }

  function chartData(name, data) {
    var spec = SPECS[name];
    return [data.t].concat(spec.series.map(function (line) {
      var values = data.series[line[0]];
      return spec.factor ? values.map(function (value) { return value === null ? null : value * spec.factor; }) : values;
    }));
  }

  // A point with no filled neighbour has no line to draw: a dot marks it.
  function isolated(u, index) {
    var values = u.data[index];
    var found = [];
    values.forEach(function (value, i) {
      if (value != null && values[i - 1] == null && values[i + 1] == null) { found.push(i); }
    });
    return found.length ? found : null;
  }

  function visibleCharts() {
    return Array.prototype.filter.call(plotsGroup.querySelectorAll(".chart"), function (box) { return !box.hidden; });
  }

  function chartOptions(name, mount, last, colors) {
    var spec = SPECS[name];
    // About 24 px per y step on the plot (the box less the padding), two
    // to four steps; the range sets the steps, the splits read them.
    var intervals = Math.max(2, Math.min(4, Math.floor((Number(mount.getAttribute("data-height")) - 18) / 24)));
    var axis = null;
    return {
      width: Math.max(200, mount.clientWidth),
      height: mount.clientHeight,
      legend: { show: false },
      // Fixed padding: an automatic one would follow each chart's axis
      // labels and give the charts different x scales.
      padding: [10, 24, 8, 0],
      cursor: { sync: { key: "tokencrate-history", setSeries: false }, y: false, points: { show: false },
        drag: { x: true, y: false, setScale: false, dist: 8 } },
      scales: { y: { range: function (u, min, max) {
        axis = yAxis(max, spec.whole, intervals);
        return [0, max > 0 ? Math.max(max * 1.1, axis.top) : axis.top];
      } } },
      axes: [
        { stroke: colors.muted, font: AXIS_FONT, size: last ? X_AXIS : 0, gap: 4, ticks: { show: false },
          grid: { stroke: colors.grid, width: 1 },
          values: last ? undefined : function (u, splits) { return splits.map(function () { return ""; }); } },
        { stroke: colors.muted, font: AXIS_FONT, size: Y_AXIS, gap: 6, ticks: { show: false },
          grid: { stroke: colors.grid, width: 1 },
          splits: function (u) {
            if (!axis) { axis = yAxis(u.scales.y.max, spec.whole, intervals); }
            var splits = [];
            for (var i = 0; i * axis.step <= axis.top * (1 + 1e-9); i += 1) { splits.push(Number((i * axis.step).toPrecision(12))); }
            return splits;
          },
          values: function (u, splits) { return splits.map(function (value) { return compact.format(value); }); } }
      ],
      series: [{}].concat(spec.series.map(function (line) {
        return { label: line[1], stroke: colors[line[2]], width: line[3] ? 1.5 : 2, dash: line[3] || undefined,
          paths: line[4] ? uPlot.paths.stepped({ align: 1 }) : undefined, spanGaps: false,
          points: { show: false, filter: isolated, fill: colors[line[2]] } };
      })),
      hooks: { drawAxes: [drawGaps], setCursor: [onCursor], setSelect: [onSelect] }
    };
  }

  // The plot area's place in the box, for the profile band and skeletons.
  function placeBand() {
    var first = charts[0];
    if (!first) { return; }
    var ratio = window.devicePixelRatio || 1;
    chartsBox.style.setProperty("--plot-left", first.chart.bbox.left / ratio + "px");
    chartsBox.style.setProperty("--plot-width", first.chart.bbox.width / ratio + "px");
  }

  function buildCharts(forPrint) {
    charts.forEach(function (entry) { entry.chart.destroy(); });
    charts = [];
    if (!shown || typeof uPlot === "undefined") { return; }
    var colors = palette(forPrint);
    var boxes = visibleCharts();
    boxes.forEach(function (box, index) {
      var name = box.getAttribute("data-chart");
      var mount = box.querySelector(".plot");
      var last = index === boxes.length - 1;
      // The last chart carries the time axis under its plot.
      mount.style.height = Number(mount.getAttribute("data-height")) + (last ? X_AXIS : 0) + "px";
      var chart = new uPlot(chartOptions(name, mount, last, colors), chartData(name, shown), mount);
      chart.hatchFill = hatch(chart.ctx, colors.grid);
      chart.redraw(false, false);
      charts.push({ name: name, chart: chart, mount: mount, last: last });
    });
    placeBand();
  }

  function drawCharts() {
    var boxes = visibleCharts();
    var same = charts.length === boxes.length && charts.every(function (entry, index) {
      return entry.mount === boxes[index].querySelector(".plot");
    });
    if (!same) { buildCharts(false); return; }
    charts.forEach(function (entry) { entry.chart.setData(chartData(entry.name, shown)); });
    if (held !== null) { holdAt(Math.min(held, shown.t.length - 1)); }
  }

  // -- The cursor readout: one line for all charts, the pointer's or the
  // keyboard's time.
  var HINT = "Point at a chart, or focus the charts and press the arrow keys, to read one time; "
    + "drag across a chart to zoom.";
  function profileAt(t) {
    var span = shown.profiles.filter(function (item) { return item[0] <= t && t < item[1]; })[0];
    return span ? span[2] : null;
  }
  function show(index) {
    if (index === null || index === undefined || !shown) { fill(readout, [HINT]); return; }
    var series = shown.series, t = shown.t[index];
    var parts = [["b", when(t)]];
    function value(key, digits, factor) {
      var raw = series[key][index];
      return typeof raw === "number" ? number(raw * (factor || 1), digits) : "–";
    }
    if (series.up[index] === null) {
      parts.push(" · no samples");
    } else {
      parts.push(" · " + (profileAt(t) || "no profile"),
        " · generation " + value("generation_busy", 1) + " tokens/s",
        " · prompt " + value("prompt_busy", 0) + " tokens/s",
        " · " + value("running", 0) + " running, " + value("queued", 0) + " queued");
      if (charts.some(function (entry) { return entry.name === "memory"; })) {
        parts.push(" · GPU " + value("gpu_memory_mib", 1, 1 / 1024) + " GiB, " + value("gpu_power_w", 0) + " W");
      }
    }
    fill(readout, parts);
  }
  function onCursor(u) {
    if (!charts.length || u !== charts[0].chart) { return; }
    show(u.cursor.idx === null || u.cursor.idx === undefined ? held : u.cursor.idx);
  }
  function holdAt(index) {
    held = index;
    var u = charts[0] && charts[0].chart;
    if (u) { u.setCursor({ left: u.valToPos(shown.t[index], "x"), top: 1 }, true, true); }
    show(index);
  }
  function release() {
    held = null;
    if (charts[0]) { charts[0].chart.setCursor({ left: -10, top: -10 }, true, true); }
    show(null);
  }
  plotsGroup.addEventListener("keydown", function (event) {
    if (!shown || !charts.length) { return; }
    var lastIndex = shown.t.length - 1, step = event.shiftKey ? 10 : 1;
    var filled = filledIndexes(shown);
    var start = filled.length ? filled[filled.length - 1] : lastIndex;
    if (event.key === "ArrowRight") { holdAt(held === null ? start : Math.min(lastIndex, held + step)); }
    else if (event.key === "ArrowLeft") { holdAt(held === null ? start : Math.max(0, held - step)); }
    else if (event.key === "Home") { holdAt(0); }
    else if (event.key === "End") { holdAt(lastIndex); }
    else if (event.key === "Escape" && held !== null) { release(); }
    else { return; }
    event.preventDefault();
  });
  // The readout speaks while the keyboard moves it, not under the pointer.
  plotsGroup.addEventListener("focus", function () { readout.setAttribute("aria-live", "polite"); });
  plotsGroup.addEventListener("blur", function () {
    readout.setAttribute("aria-live", "off");
    if (held !== null) { release(); }
  });
  plotsGroup.addEventListener("pointermove", function () { held = null; }, true);

  // -- Zoom: a drag across any chart, or the presets; `×` returns.
  function onSelect(u) {
    if (u.select.width < 2) { return; }
    var from = u.posToVal(u.select.left, "x"), to = u.posToVal(u.select.left + u.select.width, "x");
    u.setSelect({ left: 0, top: 0, width: 0, height: 0 }, false);
    zoomTo(from, to);
  }
  function zoomTo(from, to) {
    from = Math.floor(from);
    to = Math.min(Math.ceil(to), Math.floor(Date.now() / 1000));
    if (to - from < NARROWEST) { from = Math.floor((from + to - NARROWEST) / 2); to = from + NARROWEST; }
    // The synced charts each report one drag: the first one zooms.
    if (zoom && zoom.from === from && zoom.to === to) { return; }
    zoom = { from: from, to: to };
    showRange();
    // The charts follow at once; the finer points arrive with the answer.
    charts.forEach(function (entry) { entry.chart.setScale("x", { min: from, max: to }); });
    historyLoop.now();
  }
  function showRange() {
    var custom = select.querySelector('option[value="custom"]');
    if (zoom) {
      var text = "Custom " + windowText(zoom.from, zoom.to);
      customButton.querySelector(".when").textContent = text;
      customButton.querySelector(".back").textContent = ", back to the last " + LABELS[range];
      customButton.hidden = false;
      radios.forEach(function (radio) { radio.checked = false; });
      if (!custom) {
        custom = document.createElement("option");
        custom.value = "custom";
        select.insertBefore(custom, select.firstChild);
      }
      custom.textContent = text;
      select.value = "custom";
    } else {
      var focused = customButton.contains(document.activeElement);
      customButton.hidden = true;
      radios.forEach(function (radio) { radio.checked = radio.value === range; });
      if (custom) { select.removeChild(custom); }
      select.value = range;
      if (focused) {
        var checked = radios.filter(function (radio) { return radio.checked; })[0];
        (checked && checked.offsetParent ? checked : select).focus();
      }
    }
  }
  customButton.addEventListener("click", function () {
    zoom = null;
    showRange();
    historyLoop.now();
  });

  // -- The profile band: each span with its name, the stretches with
  // samples but no profile as "none", and those without samples hatched.
  function drawProfiles(data) {
    while (profileBand.firstChild) { profileBand.removeChild(profileBand.firstChild); }
    var first = data.t[0], last = data.t[data.t.length - 1], width = last - first;
    if (width <= 0) { return; }
    var pieces = data.profiles.map(function (span) { return [span[0], span[1], "span", span[2]]; });
    runs(data, false).forEach(function (run) {
      pieces.push([data.t[run[0]], data.t[run[1]] + data.bucket_s, "gap", "no samples"]);
    });
    runs(data, true).forEach(function (run) {
      var at = data.t[run[0]], end = data.t[run[1]] + data.bucket_s;
      data.profiles.forEach(function (span) {
        if (span[1] <= at || span[0] >= end) { return; }
        if (span[0] - at >= data.bucket_s) { pieces.push([at, span[0], "none", "none"]); }
        at = Math.max(at, span[1]);
      });
      if (end - at >= data.bucket_s) { pieces.push([at, end, "none", "none"]); }
    });
    pieces.sort(function (a, b) { return a[0] - b[0]; }).forEach(function (piece) {
      var start = Math.max(first, piece[0]), end = Math.min(last, piece[1]);
      if (end <= start) { return; }
      var item = document.createElement("li");
      item.className = piece[2];
      item.style.left = (100 * (start - first) / width).toFixed(3) + "%";
      item.style.width = (100 * (end - start) / width).toFixed(3) + "%";
      item.title = piece[3] + ", " + windowText(piece[0], piece[1]);
      fill(item, [piece[3], ["span", ", " + windowText(piece[0], piece[1])]]);
      item.lastChild.className = "visually-hidden";
      profileBand.appendChild(item);
    });
  }

  // -- The profiles of the range, as the server counted them.
  function drawTable(data, gpu) {
    profileTable.caption.textContent = "Profiles in " + scopeText();
    var body = profileTable.tBodies[0];
    while (body.firstChild) { body.removeChild(body.firstChild); }
    function speed(value, digits) { return value === null ? "–" : number(value, digits); }
    data.profile_table.forEach(function (row) {
      var cells = [
        [row.name, "mono"], [duration(row.loaded_s), "n"], [row.generated_tokens.toLocaleString(), "n"],
        [speed(row.generation_p50, 1), "n"], [speed(row.generation_p90, 1), "n"], [speed(row.prompt_p50, 0), "n"],
        [row.queued_s ? duration(row.queued_s) : "none", "n"]
      ];
      if (gpu) {
        cells.push([row.gpu_memory_max_mib === null ? "–" : number(row.gpu_memory_max_mib / 1024, 1), "n"]);
      }
      cells.push([acceptanceText(row.draft_acceptance), "n"]);
      var tr = document.createElement("tr");
      cells.forEach(function (cell) {
        var td = document.createElement("td");
        td.className = cell[1];
        td.textContent = cell[0];
        tr.appendChild(td);
      });
      body.appendChild(tr);
    });
    if (!data.profile_table.length) {
      var tr = document.createElement("tr"), td = document.createElement("td");
      td.colSpan = gpu ? 9 : 8;
      td.className = "empty";
      td.textContent = "No profile was loaded in " + scopeText() + ".";
      tr.appendChild(td);
      body.appendChild(tr);
    }
  }

  function renderHistory(data, asked) {
    noteGpu(data);
    historyScope.textContent = (zoom ? windowText(zoom.from, zoom.to) : "last " + LABELS[asked]) + " · "
      + pointsText(data.bucket_s);
    lastHistory = { data: data, scope: scopeText() };
    takeawayLine.textContent = data.takeaway;
    historyLine(data, lastHistory.scope);
    var gpu = data.gpu || device === "nvidia";
    historyGpu.hidden = gpu;
    fill(historyGpu, ["No GPU charts: GPU memory and power come from ", ["code", "nvidia-smi"],
      ", and this host's model service runs on ", ["code", device || "no GPU"], "."]);
    Array.prototype.forEach.call(historyBand.querySelectorAll("[data-gpu]"), function (node) { node.hidden = !gpu; });
    shown = data;
    drawCharts();
    drawProfiles(data);
    drawTable(data, gpu);
    chartsBox.setAttribute("data-state", "ready");
    if (held === null) { show(null); }
  }

  var historyLoop = loop("history", function () {
    if (!historyShown) { return Promise.resolve(); }
    var asked = range, window_ = zoom;
    var query = window_ ? "from=" + window_.from + "&to=" + window_.to : "range=" + encodeURIComponent(asked);
    var slow = setTimeout(function () {
      historyBand.setAttribute("aria-busy", "true");
      chartsBox.setAttribute("data-state", "loading");
      historySummary.textContent = window_ ? "Reading the samples of " + windowText(window_.from, window_.to) + "…"
        : "Reading " + LABELS[asked] + " of samples…";
    }, SLOW);
    function done() {
      clearTimeout(slow);
      historyBand.removeAttribute("aria-busy");
    }
    return get("/history?" + query).then(function (data) {
      if (asked !== range || window_ !== zoom) { return; }
      historyNotice.hidden = true;
      cleared("history");
      renderHistory(data, asked);
    }, function (error) { readFailed(error, "history"); }).then(done, function (error) { done(); throw error; });
  }, function () { return HISTORY_EVERY; });

  function choose(value) {
    if (!LABELS[value] || (value === range && !zoom)) { return; }
    range = value;
    zoom = null;
    showRange();
    var url = new URL(window.location.href);
    if (value === defaultRange) { url.searchParams.delete("range"); } else { url.searchParams.set("range", value); }
    window.history.replaceState(null, "", url);
    historyLoop.now();
  }
  radios.forEach(function (radio) { radio.addEventListener("change", function () { choose(radio.value); }); });
  select.addEventListener("change", function () { choose(select.value); });

  // The charts follow the width, the color scheme, and printing.
  if (typeof ResizeObserver !== "undefined") {
    var plotsWidth = 0;
    new ResizeObserver(function (entries) {
      var width = Math.round(entries[0].contentRect.width);
      if (width === plotsWidth) { return; }
      plotsWidth = width;
      charts.forEach(function (entry) {
        entry.chart.setSize({ width: Math.max(200, entry.mount.clientWidth), height: entry.mount.clientHeight });
      });
      placeBand();
    }).observe(plotsGroup);
  }
  var scheme = window.matchMedia("(prefers-color-scheme: dark)");
  if (typeof scheme.addEventListener === "function") {
    scheme.addEventListener("change", function () { window.requestAnimationFrame(function () { buildCharts(false); }); });
  }
  window.addEventListener("beforeprint", function () { buildCharts(true); });
  window.addEventListener("afterprint", function () { buildCharts(false); });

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
    // A disclosure ("N more") is found again by its key, not its place:
    // the rows may sort differently once the new band is in.
    var opened = Array.prototype.map.call(band.querySelectorAll("details[open][data-key]"), function (details) {
      return details.getAttribute("data-key");
    });
    var active = document.activeElement;
    var summaryKey = active && active.matches("details[data-key] > summary") && band.contains(active) ?
      active.parentNode.getAttribute("data-key") : null;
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
    Array.prototype.forEach.call(band.querySelectorAll("details[data-key]"), function (details) {
      var name = details.getAttribute("data-key");
      if (opened.indexOf(name) >= 0) { details.open = true; }
      if (name === summaryKey) { again = details.querySelector("summary"); }
    });
    if (again) { again.focus({ preventScroll: true }); }
  }

  var usageLoop = loop("usage", function () {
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
