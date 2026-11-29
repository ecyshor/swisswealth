(function () {
  "use strict";
  var fmt = function (n) {
    return Math.round(n).toString().replace(/\B(?=(\d{3})+(?!\d))/g, "'");
  };
  var PALETTE = ["#2563eb", "#16a34a", "#d97706", "#9333ea", "#dc2626", "#0891b2", "#be185d", "#65a30d"];
  var textColor = function () {
    return getComputedStyle(document.documentElement).getPropertyValue("--muted").trim() || "#6b7280";
  };

  function data(id) {
    var el = document.getElementById(id + "-data");
    return el ? JSON.parse(el.textContent) : null;
  }

  function render(canvas) {
    var d = data(canvas.id);
    if (!d || typeof Chart === "undefined") return;
    var kind = canvas.dataset.kind;
    var grid = { color: "rgba(128,128,128,.15)" };
    var tick = { color: textColor() };
    var tooltipNum = { callbacks: { label: function (c) {
      var v = c.parsed.y !== undefined && c.parsed.y !== null ? c.parsed.y : c.parsed;
      return (c.dataset.label || c.label) + ": " + fmt(v);
    } } };
    var cfg;
    if (kind === "area") {
      cfg = { type: "line", data: { labels: d.labels, datasets: d.datasets.map(function (s) {
        return { label: s.label, data: s.data, fill: true, borderColor: s.color, backgroundColor: s.color + "99", pointRadius: 0, borderWidth: 1.5, tension: 0.15 };
      }) }, options: { responsive: true, maintainAspectRatio: false, interaction: { mode: "index", intersect: false },
        scales: { x: { ticks: Object.assign({ maxTicksLimit: 10 }, tick), grid: grid },
          y: { stacked: true, ticks: Object.assign({ callback: fmt }, tick), grid: grid } },
        plugins: { tooltip: tooltipNum, legend: { labels: { color: tick.color } } } } };
    } else if (kind === "doughnut") {
      cfg = { type: "doughnut", data: { labels: d.labels, datasets: [{ data: d.values,
        backgroundColor: d.colors || d.labels.map(function (_, i) { return PALETTE[i % PALETTE.length]; }), borderWidth: 0 }] },
        options: { responsive: true, maintainAspectRatio: false, plugins: { tooltip: tooltipNum, legend: { position: "bottom", labels: { color: tick.color } } } } };
    } else if (kind === "account") {
      var est = d.estimated || [];
      var estAt = function (i) { return !!est[i]; };
      var sets = [{ label: "Value", data: d.values, borderColor: "#2563eb", backgroundColor: "#2563eb33", fill: true,
        borderWidth: 2, tension: 0.1, spanGaps: false,
        pointRadius: d.daily ? 0 : 3,
        pointBackgroundColor: function (c) { return estAt(c.dataIndex) ? "#93b4f5" : "#2563eb"; },
        pointBorderColor: function (c) { return estAt(c.dataIndex) ? "#93b4f5" : "#2563eb"; },
        segment: { borderDash: function (c) { return estAt(c.p1DataIndex) ? [6, 4] : undefined; },
          borderColor: function (c) { return estAt(c.p1DataIndex) ? "#93b4f5" : undefined; } } }];
      if (d.projection && d.projection.length) {
        sets.push({ label: "Projection", data: d.projection, borderColor: "#d97706", borderDash: [4, 4], fill: false,
          pointRadius: 3, borderWidth: 1.5, spanGaps: true });
      }
      var marks = d.flow_marks || [];
      if (d.net_invested && d.net_invested.length) {
        var markAt = function (i) { return marks[i] || null; };
        var markColor = function (c) { var m = markAt(c.dataIndex); return m && m.amount < 0 ? "#dc2626" : "#16a34a"; };
        sets.push({ label: "Net invested", data: d.net_invested, borderColor: "#6b7280", backgroundColor: "#6b7280",
          fill: false, stepped: true, borderWidth: 1.5, spanGaps: false,
          pointRadius: function (c) { return markAt(c.dataIndex) ? 6 : 0; },
          pointHoverRadius: function (c) { return markAt(c.dataIndex) ? 8 : 3; },
          pointStyle: "triangle",
          pointRotation: function (c) { var m = markAt(c.dataIndex); return m && m.amount < 0 ? 180 : 0; },
          pointBackgroundColor: markColor, pointBorderColor: markColor });
      }
      cfg = { type: "line", data: { labels: d.labels, datasets: sets },
        options: { responsive: true, maintainAspectRatio: false, interaction: { mode: "index", intersect: false },
          scales: { x: { ticks: Object.assign({ maxTicksLimit: 10 }, tick), grid: grid },
            y: { ticks: Object.assign({ callback: fmt }, tick), grid: grid } },
          plugins: { legend: { display: sets.length > 1, labels: { color: tick.color } },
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
        { label: "Deposits", data: d.flows, backgroundColor: "#2563eb", stack: "s" },
        { label: "Market gain", data: d.market, backgroundColor: d.market.map(function (v) { return v >= 0 ? "#16a34a" : "#dc2626"; }), stack: "s" }] },
        options: { responsive: true, maintainAspectRatio: false,
          scales: { x: { stacked: true, ticks: Object.assign({ maxTicksLimit: 12 }, tick), grid: grid },
            y: { stacked: true, ticks: Object.assign({ callback: fmt }, tick), grid: grid } },
          plugins: { legend: { labels: { color: tick.color } }, tooltip: tooltipNum } } };
    } else if (kind === "delta") {
      cfg = { type: "bar", data: { labels: d.labels, datasets: [{ label: "Δ CHF", data: d.values,
        backgroundColor: d.values.map(function (v) { return v >= 0 ? "#16a34a" : "#dc2626"; }) }] },
        options: { responsive: true, maintainAspectRatio: false,
          scales: { x: { ticks: Object.assign({ maxTicksLimit: 12 }, tick), grid: grid }, y: { ticks: Object.assign({ callback: fmt }, tick), grid: grid } },
          plugins: { legend: { display: false }, tooltip: tooltipNum } } };
    }
    if (cfg) new Chart(canvas, cfg);
  }

  function init() {
    document.querySelectorAll("canvas[data-kind]").forEach(render);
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
