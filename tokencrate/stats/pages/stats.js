(function () {
  "use strict";
  // The Usage band's behaviour, on the saved and the served page alike:
  // click-to-sort tables, the context chart, and table headers that stick
  // under the page header. The served page replaces the band in place and
  // calls `TokenCrateStats.mount()` again; sorting is delegated, so it
  // needs no rebinding.
  var root = document.documentElement;

  // A cell whose text is not its value (a byte size, a time, a host
  // list) carries the number in data-sort. A session length reads `38s`,
  // `4m 30s`, or `1h 12m`: seconds.
  function sortValue(cell) {
    if (cell.hasAttribute("data-sort")) { return Number(cell.getAttribute("data-sort")); }
    var text = cell.textContent.trim();
    if (cell.classList.contains("n")) {
      var length = /^(?:(\d+)h)?\s*(?:(\d+)m)?\s*(?:(\d+)s)?$/.exec(text);
      if (length && text) { return 3600 * (length[1] || 0) + 60 * (length[2] || 0) + 1 * (length[3] || 0); }
      var number = parseFloat(text.replace(/,/g, ""));
      return isNaN(number) ? -Infinity : number;
    }
    return text.toLowerCase();
  }

  // Sorts the body rows by the header cell's column; the header carries
  // the direction as aria-sort, which also draws the one sort glyph.
  function sort(th, ascending) {
    var table = th.closest("table");
    var index = Array.prototype.indexOf.call(th.parentNode.children, th);
    Array.prototype.forEach.call(table.querySelectorAll("thead th"), function (other) { other.removeAttribute("aria-sort"); });
    th.setAttribute("aria-sort", ascending ? "ascending" : "descending");
    var body = table.tBodies[0];
    var rows = Array.prototype.slice.call(body.rows);
    rows.sort(function (a, b) {
      var left = sortValue(a.cells[index]), right = sortValue(b.cells[index]);
      return (left < right ? -1 : left > right ? 1 : 0) * (ascending ? 1 : -1);
    });
    rows.forEach(function (row) { body.appendChild(row); });
  }
  document.addEventListener("click", function (event) {
    var button = event.target.closest && event.target.closest("thead th button");
    if (!button) { return; }
    var th = button.parentNode;
    sort(th, th.getAttribute("aria-sort") !== "ascending");
  });

  // The page header's height, for sticky table headers and anchor jumps.
  var top = document.querySelector("header.top");
  function measureTop() { if (top) { root.style.setProperty("--top", top.offsetHeight + "px"); } }
  // A table region that holds its table without scrolling lets the header
  // stick to the window; one that scrolls sideways keeps its own scroll.
  function fitTables() {
    Array.prototype.forEach.call(document.querySelectorAll(".scroll"), function (region) {
      region.classList.remove("fits");
      var table = region.querySelector("table");
      if (table && table.scrollWidth <= region.clientWidth) { region.classList.add("fits"); }
    });
  }

  var AXIS_FONT = '12px system-ui, -apple-system, "Segoe UI", sans-serif';
  var HEIGHT = 300;
  var NARROW = 500;
  var compact = new Intl.NumberFormat(undefined, { notation: "compact", maximumFractionDigits: 1 });
  var data = null, mount = null, tooltip = null, chart = null, held = null, colors = null;

  // Colors resolve to literals at build time: a canvas keeps what it was
  // drawn with, so a scheme change or printing rebuilds the chart.
  function palette(forPrint) {
    var style = getComputedStyle(root);
    var suffix = forPrint ? "-light" : "";
    function token(name) { return style.getPropertyValue(name + suffix).trim(); }
    return { series: token("--series-1"), grid: token("--grid"), axis: token("--axis"), muted: token("--muted"),
      surface: token("--surface") };
  }

  // The true ECDF value at `tokens`: the last column at or below it, not
  // the nearest sample uPlot would snap to.
  function shareAt(tokens) {
    var share = 0;
    for (var i = 0; i < data.x.length && data.x[i] <= tokens; i += 1) { share = data.values[i]; }
    return share;
  }

  function hideTooltip() { if (tooltip) { tooltip.style.visibility = "hidden"; } }

  function renderTooltip(tokens, leftPx) {
    while (tooltip.firstChild) { tooltip.removeChild(tooltip.firstChild); }
    var at = document.createElement("div");
    at.className = "at";
    at.textContent = "≤ " + Math.round(tokens).toLocaleString() + " tokens";
    var fit = Math.round(100 * shareAt(tokens));
    var row = document.createElement("div");
    var value = document.createElement("b");
    value.textContent = fit + "% fit";
    row.appendChild(value);
    row.appendChild(document.createTextNode(" · " + (100 - fit) + "% would not"));
    tooltip.appendChild(at);
    tooltip.appendChild(row);
    tooltip.style.visibility = "visible";
    var figure = mount.parentNode.getBoundingClientRect();
    var over = chart.over.getBoundingClientRect();
    var pixelX = over.left - figure.left + leftPx;
    tooltip.style.top = (over.top - figure.top + 8) + "px";
    tooltip.style.left = "0px";
    var width = tooltip.getBoundingClientRect().width;
    var left = pixelX + 12 + width > figure.width ? pixelX - width - 12 : pixelX + 12;
    tooltip.style.left = Math.max(0, left) + "px";
  }

  function onCursor(u) {
    if (u.cursor.left == null || u.cursor.left < 0) {
      hideTooltip();
      return;
    }
    // A keyboard-held position is exact; a pointer position round-trips
    // through pixels, which is as fine as a pointer can say.
    var tokens = held !== null ? held : Math.min(data.xmax, Math.max(0, u.posToVal(u.cursor.left, "x")));
    renderTooltip(tokens, u.cursor.left);
  }

  // One split per tick, every second or fourth one on a narrow chart, so
  // labels keep at least 56 px apart.
  function xSplits(u) {
    var width = u.bbox.width / (window.devicePixelRatio || 1);
    var step = data.tick;
    while (step < data.xmax && (data.xmax / step) * 56 > width) { step *= 2; }
    var splits = [];
    for (var value = 0; value <= data.xmax; value += step) { splits.push(value); }
    return splits;
  }

  // The reference marks (the compaction p50, one profile's slot) as labelled
  // hairlines over the plot, their labels stacked; below NARROW px a label
  // is its short name and a compact number. A slot beyond the axis is named
  // at its right edge. Drawn after the series, in canvas pixels.
  function drawMarks(u) {
    var ctx = u.ctx;
    var ratio = window.devicePixelRatio || 1;
    var box = u.bbox;
    var narrow = box.width / ratio < NARROW;
    ctx.save();
    ctx.font = (12 * ratio) + 'px system-ui, -apple-system, "Segoe UI", sans-serif';
    ctx.textBaseline = "top";
    ctx.lineWidth = ratio;
    ctx.strokeStyle = colors.muted;
    data.marks.forEach(function (mark, index) {
      var x = mark.beyond ? box.left + box.width : Math.round(u.valToPos(mark.value, "x", true));
      ctx.beginPath();
      ctx.moveTo(x, box.top);
      ctx.lineTo(x, box.top + box.height);
      ctx.stroke();
      var right = x > box.left + box.width / 2;
      ctx.textAlign = right ? "right" : "left";
      var label = narrow ? mark.short + " " + compact.format(mark.value) : mark.label + " " + mark.value.toLocaleString();
      label += mark.beyond ? " →" : "";
      var textX = x + (right ? -4 : 4) * ratio;
      var textY = box.top + (4 + 16 * index) * ratio;
      var width = ctx.measureText(label).width;
      // A surface-colored backing keeps the label legible over the lines.
      ctx.fillStyle = colors.surface;
      ctx.fillRect(right ? textX - width - 2 * ratio : textX - 2 * ratio, textY - ratio, width + 4 * ratio, 15 * ratio);
      ctx.fillStyle = colors.muted;
      ctx.fillText(label, textX, textY);
    });
    ctx.restore();
  }

  function options(width) {
    return {
      width: width,
      height: HEIGHT,
      legend: { show: false },
      cursor: { y: false, points: { show: false }, drag: { x: false, y: false } },
      scales: { x: { time: false, range: [0, data.xmax] }, y: { range: [0, 1] } },
      axes: [
        {
          stroke: colors.muted,
          font: AXIS_FONT,
          size: 34,
          gap: 6,
          label: "context size (tokens)",
          labelFont: AXIS_FONT,
          labelSize: 16,
          labelGap: 2,
          ticks: { show: false },
          border: { show: true, stroke: colors.axis, width: 1 },
          grid: { stroke: colors.grid, width: 1 },
          splits: xSplits,
          values: function (u, splits) {
            return splits.map(function (value) { return value === 0 ? "0" : value / 1024 + "K"; });
          }
        },
        {
          stroke: colors.muted,
          font: AXIS_FONT,
          size: 48,
          gap: 8,
          label: "requests that fit",
          labelFont: AXIS_FONT,
          labelSize: 16,
          labelGap: 2,
          ticks: { show: false },
          grid: { stroke: colors.grid, width: 1 },
          splits: function () { return [0, 0.25, 0.5, 0.75, 1]; },
          values: function (u, splits) {
            return splits.map(function (value) { return Math.round(100 * value) + "%"; });
          }
        }
      ],
      series: [{}, { label: "requests", stroke: colors.series, width: 2, paths: uPlot.paths.stepped({ align: 1 }),
        points: { show: false } }],
      hooks: { setCursor: [onCursor], draw: [drawMarks] }
    };
  }

  function chartWidth() { return Math.max(240, mount.clientWidth); }

  function build(forPrint) {
    held = null;
    if (chart) { chart.destroy(); chart = null; }
    hideTooltip();
    if (!data) { return; }
    colors = palette(forPrint);
    chart = new uPlot(options(chartWidth()), [data.x, data.values], mount);
  }

  // Arrow keys hold the crosshair at an x the pointer then takes over.
  function onKey(event) {
    if (!chart) { return; }
    var step = data.xmax / 64;
    if (event.key === "ArrowRight") { held = held === null ? 0 : Math.min(data.xmax, held + step); }
    else if (event.key === "ArrowLeft") { held = held === null ? 0 : Math.max(0, held - step); }
    else if (event.key === "Escape") { held = null; chart.setCursor({ left: -10, top: -10 }); hideTooltip(); return; }
    else { return; }
    event.preventDefault();
    chart.setCursor({ left: chart.valToPos(held, "x"), top: chart.over.clientHeight / 2 });
  }

  var resized = typeof ResizeObserver === "undefined" ? null : new ResizeObserver(function () {
    if (chart && Math.abs(chart.width - chartWidth()) > 1) { chart.setSize({ width: chartWidth(), height: HEIGHT }); }
  });

  // (Re)builds the chart from the island in the document and fits the tables.
  function mountUsage() {
    if (resized && mount) { resized.unobserve(mount); }
    var island = document.getElementById("ecdf-data");
    mount = document.getElementById("ecdf");
    tooltip = document.getElementById("tooltip");
    data = island && mount && tooltip && typeof uPlot !== "undefined" ? JSON.parse(island.textContent) : null;
    if (chart) { chart.destroy(); chart = null; }
    fitTables();
    if (!data) { return; }
    mount.addEventListener("keydown", onKey);
    // Capture phase: the pointer takes over before uPlot's own mousemove
    // re-renders the tooltip, so it can never read a stale held position.
    mount.addEventListener("pointermove", function () { held = null; }, true);
    mount.addEventListener("blur", function () { held = null; if (chart) { chart.setCursor({ left: -10, top: -10 }); } hideTooltip(); });
    build(false);
    if (resized) { resized.observe(mount); }
  }

  window.TokenCrateStats = { mount: mountUsage, sort: sort };
  measureTop();
  mountUsage();
  if (typeof ResizeObserver !== "undefined") {
    var bodyWidth = 0;
    new ResizeObserver(function () { measureTop(); }).observe(top || document.body);
    new ResizeObserver(function (entries) {
      var width = Math.round(entries[0].contentRect.width);
      if (width !== bodyWidth) { bodyWidth = width; fitTables(); }
    }).observe(document.body);
  }
  var scheme = window.matchMedia("(prefers-color-scheme: dark)");
  if (typeof scheme.addEventListener === "function") {
    scheme.addEventListener("change", function () { window.requestAnimationFrame(function () { build(false); }); });
  }
  window.addEventListener("beforeprint", function () { build(true); });
  window.addEventListener("afterprint", function () { build(false); });
})();
