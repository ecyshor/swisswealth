(function () {
  "use strict";

  var fmt = function (n) {
    return Math.round(n).toString().replace(/\B(?=(\d{3})+(?!\d))/g, "'");
  };
  var signed = function (n) {
    return (n > 0 ? "+" : "") + fmt(n);
  };
  var cssVar = function (name) {
    var v = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
    return v || "#888888";
  };
  // dataset colours may be CSS custom property names ("--cash") or plain hex
  var resolve = function (c) {
    return typeof c === "string" && c.indexOf("--") === 0 ? cssVar(c) : c;
  };
  var textColor = function () {
    return cssVar("--muted");
  };

  function data(id) {
    var el = document.getElementById(id + "-data");
    return el ? JSON.parse(el.textContent) : null;
  }

  var charts = [];

  function quietGrid() {
    return { color: cssVar("--border") };
  }

  function render(canvas) {
    var d = data(canvas.id);
    if (!d || typeof Chart === "undefined") return;
    var kind = canvas.dataset.kind;
    var grid = quietGrid();
    var tick = { color: textColor() };
    var tooltipNum = { callbacks: { label: function (c) {
      var v = c.parsed.y !== undefined && c.parsed.y !== null ? c.parsed.y : c.parsed;
      return (c.dataset.label || c.label) + ": " + fmt(v);
    } } };
    var cfg;
    if (kind === "area") {
      cfg = { type: "line", data: { labels: d.labels, datasets: d.datasets.map(function (s, i) {
        var col = resolve(s.color);
        return { label: s.label, data: s.data, fill: i === 0 ? "origin" : "-1", borderColor: col, backgroundColor: col + "99", pointRadius: 0, borderWidth: 1.5, tension: 0.15 };
      }) }, options: { responsive: true, maintainAspectRatio: false, interaction: { mode: "index", intersect: false },
        scales: { x: { grid: { display: false }, ticks: Object.assign({ maxTicksLimit: 10 }, tick) },
          y: { stacked: true, ticks: Object.assign({ callback: fmt, maxTicksLimit: 6 }, tick), grid: grid } },
        plugins: { tooltip: tooltipNum, legend: { align: "start", labels: { color: tick.color, boxWidth: 10, boxHeight: 10 } } } } };
    } else if (kind === "savings") {
      var bg = cssVar("--bg");
      var complete = d.complete || [];
      var parts = [
        { key: "cash", label: "Kept in bank", color: cssVar("--cash") },
        { key: "securities", label: "Invested", color: cssVar("--securities") },
        { key: "pension", label: "Pension", color: cssVar("--pension") },
      ];
      var sets = [];
      var solid = { "Saved": cssVar("--text") };
      parts.forEach(function (p) {
        var vals = d[p.key] || [];
        solid[p.label] = p.color;
        if (p.key !== "cash" && vals.every(function (v) { return !v; })) return;  // hide empty series
        sets.push({ type: "bar", label: p.label, data: vals, stack: "s", order: 2, pointStyle: "rectRounded",
          backgroundColor: vals.map(function (v, i) { return complete[i] === false ? p.color + "66" : p.color; }),
          maxBarThickness: 28, borderRadius: 3, borderWidth: 2, borderColor: bg, borderSkipped: false });
      });
      // overlay: the saved total as point markers only, drawn on top (lower order draws later)
      sets.push({ type: "line", label: "Saved", data: d.saved || [], stack: "total", order: 1, pointStyle: "circle",
        showLine: false, fill: false, pointRadius: 4.5, pointHoverRadius: 6,
        pointBackgroundColor: cssVar("--text"), pointBorderColor: bg, pointBorderWidth: 2 });
      // legend swatches always use the solid series colour, even if the first bar is faded
      var baseGenerate = Chart.defaults.plugins.legend.labels.generateLabels;
      var solidLabels = function (chart) {
        var items = baseGenerate(chart);
        items.forEach(function (it) {
          var c = solid[it.text];
          if (c) { it.fillStyle = c; it.strokeStyle = c; }
        });
        return items;
      };
      var border = cssVar("--border");
      cfg = { type: "bar", data: { labels: d.labels, datasets: sets },
        options: { responsive: true, maintainAspectRatio: false, interaction: { mode: "index", intersect: false },
          scales: {
            x: { stacked: true, grid: { display: false }, ticks: Object.assign({ maxTicksLimit: 12 }, tick) },
            y: { stacked: true, grid: { color: function (ctx) {
              return ctx.tick && ctx.tick.value === 0 ? cssVar("--muted") : border;
            } }, ticks: Object.assign({ callback: fmt, maxTicksLimit: 6 }, tick) },
          },
          plugins: {
            legend: { align: "start", labels: { color: tick.color, boxWidth: 10, boxHeight: 10, usePointStyle: true, generateLabels: solidLabels } },
            tooltip: { itemSort: function (a, b) { return a.datasetIndex - b.datasetIndex; }, callbacks: {
              label: function (c) { return c.dataset.label + ": " + signed(c.parsed.y); },
              footer: function (items) {
                if (!items.length) return "";
                return complete[items[0].dataIndex] === false ? "Incomplete month" : "";
              },
            } },
          } } };
    } else if (kind === "account") {
      var accent = cssVar("--accent");
      var estColor = accent + "66";
      var est = d.estimated || [];
      var estAt = function (i) { return !!est[i]; };
      var sets = [{ label: "Value", data: d.values, borderColor: accent, backgroundColor: accent + "33", fill: true,
        borderWidth: 2, tension: 0.1, spanGaps: false,
        pointRadius: d.daily ? 0 : 3,
        pointBackgroundColor: function (c) { return estAt(c.dataIndex) ? estColor : accent; },
        pointBorderColor: function (c) { return estAt(c.dataIndex) ? estColor : accent; },
        segment: { borderDash: function (c) { return estAt(c.p1DataIndex) ? [6, 4] : undefined; },
          borderColor: function (c) { return estAt(c.p1DataIndex) ? estColor : undefined; } } }];
      if (d.projection && d.projection.length) {
        sets.push({ label: "Projection", data: d.projection, borderColor: cssVar("--pension"), borderDash: [4, 4], fill: false,
          pointRadius: 3, borderWidth: 1.5, spanGaps: true });
      }
      var marks = d.flow_marks || [];
      if (d.net_invested && d.net_invested.length) {
        var markAt = function (i) { return marks[i] || null; };
        var markColor = function (c) { var m = markAt(c.dataIndex); return m && m.amount < 0 ? cssVar("--neg") : cssVar("--pos"); };
        sets.push({ label: "Net invested", data: d.net_invested, borderColor: cssVar("--muted"), backgroundColor: cssVar("--muted"),
          fill: false, stepped: true, borderWidth: 1.5, spanGaps: false,
          pointRadius: function (c) { return markAt(c.dataIndex) ? 6 : 0; },
          pointHoverRadius: function (c) { return markAt(c.dataIndex) ? 8 : 3; },
          pointStyle: "triangle",
          pointRotation: function (c) { var m = markAt(c.dataIndex); return m && m.amount < 0 ? 180 : 0; },
          pointBackgroundColor: markColor, pointBorderColor: markColor });
      }
      cfg = { type: "line", data: { labels: d.labels, datasets: sets },
        options: { responsive: true, maintainAspectRatio: false, interaction: { mode: "index", intersect: false },
          scales: { x: { grid: { display: false }, ticks: Object.assign({ maxTicksLimit: 10 }, tick) },
            y: { ticks: Object.assign({ callback: fmt, maxTicksLimit: 6 }, tick), grid: grid } },
          plugins: { legend: { display: sets.length > 1, align: "start", labels: { color: tick.color, boxWidth: 10, boxHeight: 10 } },
            tooltip: { callbacks: { label: tooltipNum.callbacks.label,
              afterLabel: function (c) {
                if (c.dataset.label === "Net invested") {
                  var m = marks[c.dataIndex];
                  return m ? m.text.map(function (t) { return (m.amount < 0 ? "Withdrawal " : "Deposit ") + t; }) : "";
                }
                if (c.datasetIndex !== 0) return "";
                var note = (d.notes || [])[c.dataIndex];
                return (estAt(c.dataIndex) ? "estimated" : "") + (note ? (estAt(c.dataIndex) ? ": " : "") + note : "");
              } } } } } };
    } else if (kind === "delta" && d.flows) {
      cfg = { type: "bar", data: { labels: d.labels, datasets: [
        { label: "Deposits", data: d.flows, backgroundColor: cssVar("--accent"), stack: "s" },
        { label: "Market gain", data: d.market, backgroundColor: d.market.map(function (v) { return v >= 0 ? cssVar("--pos") : cssVar("--neg"); }), stack: "s" }] },
        options: { responsive: true, maintainAspectRatio: false,
          scales: { x: { stacked: true, grid: { display: false }, ticks: Object.assign({ maxTicksLimit: 12 }, tick) },
            y: { stacked: true, ticks: Object.assign({ callback: fmt, maxTicksLimit: 6 }, tick), grid: grid } },
          plugins: { legend: { align: "start", labels: { color: tick.color, boxWidth: 10, boxHeight: 10 } }, tooltip: tooltipNum } } };
    } else if (kind === "delta") {
      cfg = { type: "bar", data: { labels: d.labels, datasets: [{ label: "Δ CHF", data: d.values,
        backgroundColor: d.values.map(function (v) { return v >= 0 ? cssVar("--pos") : cssVar("--neg"); }) }] },
        options: { responsive: true, maintainAspectRatio: false,
          scales: { x: { grid: { display: false }, ticks: Object.assign({ maxTicksLimit: 12 }, tick) }, y: { ticks: Object.assign({ callback: fmt, maxTicksLimit: 6 }, tick), grid: grid } },
          plugins: { legend: { display: false }, tooltip: tooltipNum } } };
    }
    if (cfg) charts.push({ canvas: canvas, chart: new Chart(canvas, cfg) });
  }

  function renderAll() {
    charts.forEach(function (c) { c.chart.destroy(); });
    charts = [];
    document.querySelectorAll("canvas[data-kind]").forEach(render);
  }

  function init() {
    if (typeof Chart !== "undefined" && window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches) {
      Chart.defaults.animation = false;
    }
    renderAll();
    // re-render on color scheme change so CSS variable colours are re-resolved
    if (window.matchMedia) {
      var mq = window.matchMedia("(prefers-color-scheme: dark)");
      var onScheme = function () { renderAll(); };
      if (mq.addEventListener) mq.addEventListener("change", onScheme);
      else if (mq.addListener) mq.addListener(onScheme);
    }
    document.querySelectorAll("select[data-autosubmit]").forEach(function (s) {
      s.addEventListener("change", function () { s.form.submit(); });
    });
    var drop = document.getElementById("drop");
    var form = document.getElementById("upload");
    if (drop && form) {
      var input = drop.querySelector("input[type=file]");
      var submit = function () { if (input.files.length) { window.htmx ? htmx.trigger(form, "submit") : form.submit(); } };
      input.addEventListener("change", submit);
      ["dragenter", "dragover"].forEach(function (ev) {
        drop.addEventListener(ev, function (e) { e.preventDefault(); drop.classList.add("over"); });
      });
      ["dragleave", "drop"].forEach(function (ev) {
        drop.addEventListener(ev, function (e) { e.preventDefault(); drop.classList.remove("over"); });
      });
      drop.addEventListener("drop", function (e) {
        input.files = e.dataTransfer.files;
        submit();
      });
    }
  }
  document.addEventListener("DOMContentLoaded", init);
})();
