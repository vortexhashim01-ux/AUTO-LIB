/* ==========================================================================
   AUTOLIB - Library Activity analytics (Dashboard)
   Additive, read-only front-end module.  Fetches /api/analytics for the
   selected date range and draws four Chart.js charts.  Existing dashboard
   code, cards and buttons are not touched.
   ========================================================================== */
(function () {
  "use strict";

  var section = document.getElementById("analytics");
  if (!section) { return; }

  /* Paper + ink palette (matches the design tokens in style.css). */
  var PALETTE = {
    ink:         "#2e4b9b",
    inkDark:     "#8fa9ea",
    returns:     "#c0b39d",
    returnsDark: "#8a847a",
    success:     "#2f6b4f",
    successDark: "#86c2a4",
    danger:      "#a5372c",
    dangerDark:  "#e58f85",
    bar:         "#7b7266",
    barDark:     "#b7aea0",
    tipBg:       "#1f1b16",
    tipFg:       "#fffaf0"
  };

  var UI_FONT = '"Instrument Sans", system-ui, -apple-system, "Segoe UI", sans-serif';
  var NUM_FONT = '"IBM Plex Mono", ui-monospace, "Cascadia Code", Consolas, monospace';

  var els = {
    label:        document.getElementById("ana-range-label"),
    msg:          document.getElementById("ana-msg"),
    custom:       document.getElementById("ana-custom"),
    from:         document.getElementById("ana-from"),
    to:           document.getElementById("ana-to"),
    totalIssued:  document.getElementById("ana-total-issued"),
    totalReturned:document.getElementById("ana-total-returned"),
    totalPending: document.getElementById("ana-total-pending"),
    totalOverdue: document.getElementById("ana-total-overdue"),
    deltaIssued:  document.getElementById("ana-delta-issued"),
    deltaReturned:document.getElementById("ana-delta-returned"),
    deltaPending: document.getElementById("ana-delta-pending"),
    deltaOverdue: document.getElementById("ana-delta-overdue"),
    cardIssued:   document.getElementById("ana-card-issued"),
    cardTrend:    document.getElementById("ana-card-trend"),
    cardStatus:   document.getElementById("ana-card-status"),
    cardTop:      document.getElementById("ana-card-top"),
    buttons:      section.querySelectorAll(".ana-range")
  };

  var MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
                "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];

  var state = {
    range: "7d",
    from: null,
    to: null,
    data: null,
    requestId: 0,
    charts: {}
  };

  var hasChartJs = typeof window.Chart !== "undefined";
  var centerTextPlugin = null;
  var centerInfo = {
    text: 0,
    label: "Total Books",
    color: "#1f1b16",
    labelColor: "#7b7266",
    fontFamily: NUM_FONT,
    labelFont: UI_FONT
  };

  /* ------------------------------------------------------------------ */
  /* Dates                                                              */
  /* ------------------------------------------------------------------ */
  function pad2(n) { return (n < 10 ? "0" : "") + n; }

  function todayDate() {
    var now = new Date();
    return new Date(now.getFullYear(), now.getMonth(), now.getDate());
  }

  function isoDate(d) {
    return d.getFullYear() + "-" + pad2(d.getMonth() + 1) + "-" + pad2(d.getDate());
  }

  function addDays(d, n) {
    var copy = new Date(d.getFullYear(), d.getMonth(), d.getDate());
    copy.setDate(copy.getDate() + n);
    return copy;
  }

  function parseIsoDate(value) {
    if (!value || !/^\d{4}-\d{2}-\d{2}$/.test(value)) { return null; }
    var parts = value.split("-");
    var d = new Date(Number(parts[0]), Number(parts[1]) - 1, Number(parts[2]));
    if (isoDate(d) !== value) { return null; }
    return d;
  }

  function daysBetween(a, b) {
    var utcA = Date.UTC(a.getFullYear(), a.getMonth(), a.getDate());
    var utcB = Date.UTC(b.getFullYear(), b.getMonth(), b.getDate());
    return Math.round((utcB - utcA) / 86400000);
  }

  function prettyDate(iso) {
    var d = parseIsoDate(iso);
    if (!d) { return iso; }
    return pad2(d.getDate()) + " " + MONTHS[d.getMonth()] + " " + d.getFullYear();
  }

  /* ------------------------------------------------------------------ */
  /* Range selection                                                    */
  /* ------------------------------------------------------------------ */
  function quickRange(kind) {
    var today = todayDate();
    if (kind === "today") { return { from: isoDate(today), to: isoDate(today) }; }
    if (kind === "7d") {
      return { from: isoDate(addDays(today, -6)), to: isoDate(today) };
    }
    if (kind === "30d") {
      return { from: isoDate(addDays(today, -29)), to: isoDate(today) };
    }
    return null;
  }

  function showError(message) {
    if (!els.msg) { return; }
    els.msg.textContent = message || "";
    els.msg.classList.toggle("is-open", Boolean(message));
  }

  function clearError() { showError(""); }

  function setLoading(loading) {
    ["cardIssued", "cardTrend", "cardStatus", "cardTop"].forEach(function (key) {
      if (els[key]) { els[key].classList.toggle("is-loading", loading); }
    });
    if (loading) {
      ["cardIssued", "cardTrend", "cardTop"].forEach(function (key) {
        if (els[key]) { els[key].classList.remove("is-empty"); }
      });
    }
  }

  function setActiveButton(kind) {
    for (var i = 0; i < els.buttons.length; i++) {
      var btn = els.buttons[i];
      var active = btn.getAttribute("data-range") === kind;
      btn.classList.toggle("is-active", active);
      btn.setAttribute("aria-pressed", active ? "true" : "false");
    }
  }

  function customSelection() {
    var fromIso = els.from ? els.from.value : "";
    var toIso = els.to ? els.to.value : "";
    if (!fromIso && !toIso) {
      showError("Choose a date or a From - To range.");
      return null;
    }
    var from = parseIsoDate(fromIso || toIso);
    var to = parseIsoDate(toIso || fromIso);
    if (!from || !to) {
      showError("Please enter valid dates.");
      return null;
    }
    var today = todayDate();
    if (from > today || to > today) {
      showError("Dates cannot be in the future.");
      return null;
    }
    if (from > to) {
      showError("The start date must be on or before the end date.");
      return null;
    }
    var span = daysBetween(from, to) + 1;
    if (span > 366) {
      showError("Choose a range of 366 days or fewer.");
      return null;
    }
    return { from: isoDate(from), to: isoDate(to) };
  }

  function updateRangeLabel(range) {
    if (!els.label) { return; }
    if (range === "today") { els.label.textContent = "Today"; return; }
    if (range === "7d") { els.label.textContent = "Last 7 days"; return; }
    if (range === "30d") { els.label.textContent = "Last 30 days"; return; }
    if (state.from && state.to) {
      els.label.textContent = state.from === state.to
        ? prettyDate(state.from)
        : prettyDate(state.from) + " - " + prettyDate(state.to);
    }
  }

  /* ------------------------------------------------------------------ */
  /* Theme-aware colours                                                */
  /* ------------------------------------------------------------------ */
  function themeColors() {
    var root = document.documentElement;
    var css = getComputedStyle(root);
    var dark = root.getAttribute("data-theme") === "dark";

    function token(name, fallback) {
      var value = css.getPropertyValue(name);
      return (value && value.trim()) || fallback;
    }

    return {
      dark: dark,
      axis: token("--chart-axis", "#7b7266"),
      grid: token("--chart-grid", "#e8e2d7"),
      card: token("--card", "#fdfbf7"),
      heading: token("--text-heading", "#1f1b16"),
      muted: token("--text-muted", "#7b7266"),
      accent: token("--accent", dark ? PALETTE.inkDark : PALETTE.ink),
      returns: dark ? PALETTE.returnsDark : PALETTE.returns,
      success: dark ? PALETTE.successDark : PALETTE.success,
      danger: dark ? PALETTE.dangerDark : PALETTE.danger,
      bar: dark ? PALETTE.barDark : PALETTE.bar,
      tipBg: token("--chart-tip-bg", PALETTE.tipBg),
      tipFg: token("--chart-tip-fg", PALETTE.tipFg)
    };
  }

  function tooltipTheme(t) {
    return {
      backgroundColor: t.tipBg,
      titleColor: t.tipFg,
      bodyColor: t.tipFg,
      borderColor: t.axis,
      borderWidth: 1,
      padding: 10,
      cornerRadius: 6,
      displayColors: true,
      boxWidth: 8,
      boxHeight: 8,
      titleFont: { family: UI_FONT, weight: "600", size: 12 },
      bodyFont: { family: UI_FONT, weight: "400", size: 12 }
    };
  }

  function legendTheme(t) {
    return {
      position: "top",
      align: "end",
      labels: {
        color: t.axis,
        boxWidth: 10,
        boxHeight: 10,
        usePointStyle: true,
        pointStyle: "rectRounded",
        padding: 14,
        font: { family: UI_FONT, size: 11.5, weight: "500" }
      }
    };
  }

  function axisTheme(t) {
    return {
      ticks: {
        color: t.axis,
        font: { family: UI_FONT, size: 10.5, weight: "400" },
        maxRotation: 0,
        autoSkip: true
      },
      grid: { color: t.grid, drawTicks: false },
      border: { color: t.grid }
    };
  }

  /* ------------------------------------------------------------------ */
  /* Percentage change                                                  */
  /* ------------------------------------------------------------------ */
  function renderDelta(el, current, previous) {
    if (!el) { return; }
    el.classList.remove("up", "down");
    el.removeAttribute("title");
    el.textContent = "";

    function value(text, arrow, direction) {
      if (arrow) {
        var span = document.createElement("span");
        span.className = "ana-delta-arrow";
        span.setAttribute("aria-hidden", "true");
        span.textContent = arrow;
        el.appendChild(span);
        el.appendChild(document.createTextNode(" " + text));
        el.classList.add(direction);
      } else {
        el.appendChild(document.createTextNode(text));
      }
    }

    if (previous === 0 && current === 0) {
      value("0%");
      el.setAttribute("title", "No change vs the previous period");
      return;
    }
    if (previous === 0) {
      value("New", "\u25B2", "up");
      el.setAttribute("title", "No activity in the previous period");
      return;
    }
    var pct = Math.round(((current - previous) / previous) * 100);
    if (pct === 0) {
      value("0%");
      el.setAttribute("title", "No change vs the previous period");
      return;
    }
    value(Math.abs(pct) + "%", pct > 0 ? "\u25B2" : "\u25BC",
          pct > 0 ? "up" : "down");
    el.setAttribute("title", "vs the previous equal-length period");
  }

  /* ------------------------------------------------------------------ */
  /* Summary strip                                                      */
  /* ------------------------------------------------------------------ */
  function renderSummary(data) {
    var totals = data.totals || {};
    var prev = data.previous || {};

    if (els.totalIssued) { els.totalIssued.textContent = totals.issued || 0; }
    if (els.totalReturned) { els.totalReturned.textContent = totals.returned || 0; }
    if (els.totalPending) { els.totalPending.textContent = totals.pending || 0; }
    if (els.totalOverdue) { els.totalOverdue.textContent = totals.overdue || 0; }

    renderDelta(els.deltaIssued, totals.issued || 0, prev.issued || 0);
    renderDelta(els.deltaReturned, totals.returned || 0, prev.returned || 0);
    renderDelta(els.deltaPending, totals.pending || 0, prev.pending || 0);
    renderDelta(els.deltaOverdue, totals.overdue || 0, prev.overdue || 0);
  }

  /* ------------------------------------------------------------------ */
  /* Chart helpers                                                      */
  /* ------------------------------------------------------------------ */
  function centerText() {
    if (centerTextPlugin) { return centerTextPlugin; }
    centerTextPlugin = {
      id: "centerText",
      afterDraw: function (chart) {
        var opts = centerInfo;
        if (!opts || opts.text === undefined || opts.text === null) { return; }
        var meta = chart.getDatasetMeta(0);
        if (!meta || !meta.data || !meta.data.length) { return; }
        var x = meta.data[0].x;
        var y = meta.data[0].y;
        var ctx = chart.ctx;
        var font = opts.fontFamily || NUM_FONT;
        var labelFont = opts.labelFont || UI_FONT;

        ctx.save();
        ctx.textAlign = "center";
        ctx.textBaseline = "middle";

        ctx.fillStyle = opts.color || "#1f1b16";
        ctx.font = "500 28px " + font;
        ctx.fillText(String(opts.text), x, y - 8);

        ctx.fillStyle = opts.labelColor || opts.color || "#7b7266";
        ctx.font = "400 11px " + labelFont;
        ctx.fillText(opts.label || "Books", x, y + 17);
        ctx.restore();
      }
    };
    return centerTextPlugin;
  }

  function upsertChart(key, canvasId, config) {
    var canvas = document.getElementById(canvasId);
    if (!canvas) { return; }
    var existing = state.charts[key];
    if (existing) {
      existing.data = config.data;
      existing.options = config.options;
      existing.update("none");
      return;
    }
    state.charts[key] = new window.Chart(canvas.getContext("2d"), config);
  }

  function hasActivity(data) {
    var issued = 0;
    var returned = 0;
    (data.issued || []).forEach(function (n) { issued += n; });
    (data.returned || []).forEach(function (n) { returned += n; });
    return issued > 0 || returned > 0;
  }

  function markEmpty(el, empty) {
    if (el) { el.classList.toggle("is-empty", empty); }
  }

  function renderCharts(data) {
    if (!hasChartJs) { return; }

    var t = themeColors();
    var labels = data.labels || [];
    var empty = !hasActivity(data);
    var tip = tooltipTheme(t);

    /* ---- Chart A: issued vs returned grouped bars ------------------ */
    markEmpty(els.cardIssued, empty);
    upsertChart("issued", "ana-chart-issued", {
      type: "bar",
      data: {
        labels: labels,
        datasets: [
          {
            label: "Issued",
            data: data.issued || [],
            backgroundColor: t.accent,
            borderRadius: 3,
            maxBarThickness: 22
          },
          {
            label: "Returned",
            data: data.returned || [],
            backgroundColor: t.returns,
            borderRadius: 3,
            maxBarThickness: 22
          }
        ]
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        animation: { duration: 320 },
        interaction: { mode: "index", intersect: false },
        plugins: {
          legend: legendTheme(t),
          tooltip: Object.assign({}, tip, {
            callbacks: {
              label: function (ctx) {
                return ctx.dataset.label + ": " + ctx.parsed.y;
              }
            }
          })
        },
        scales: {
          x: axisTheme(t),
          y: Object.assign(axisTheme(t), {
            beginAtZero: true,
            ticks: { color: t.axis, precision: 0, font: { family: UI_FONT, size: 10.5, weight: "400" } }
          })
        }
      }
    });

    /* ---- Chart B: issue trend line with soft area fill ------------- */
    markEmpty(els.cardTrend, empty);
    upsertChart("trend", "ana-chart-trend", {
      type: "line",
      data: {
        labels: labels,
        datasets: [{
          label: "Issued",
          data: data.issued || [],
          borderColor: t.accent,
          backgroundColor: t.dark ? "rgba(143, 169, 234, .14)" : "rgba(46, 75, 155, .09)",
          pointBackgroundColor: t.accent,
          pointBorderColor: t.card,
          pointRadius: 2,
          pointHoverRadius: 4.5,
          borderWidth: 2,
          fill: true,
          tension: 0.32
        }]
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        animation: { duration: 320 },
        interaction: { mode: "index", intersect: false },
        plugins: {
          legend: { display: false },
          tooltip: Object.assign({}, tip, {
            callbacks: {
              label: function (ctx) { return "Issued: " + ctx.parsed.y; }
            }
          })
        },
        scales: {
          x: axisTheme(t),
          y: Object.assign(axisTheme(t), {
            beginAtZero: true,
            ticks: { color: t.axis, precision: 0, font: { family: UI_FONT, size: 10.5, weight: "400" } }
          })
        }
      }
    });

    /* ---- Chart C: current status doughnut -------------------------- */
    var status = data.status || {};
    var statusValues = [
      status.available || 0,
      status.issued || 0,
      status.overdue || 0
    ];
    var statusTotal = statusValues[0] + statusValues[1] + statusValues[2];

    centerInfo.text = statusTotal > 0 ? (status.totalBooks || 0) : 0;
    centerInfo.label = "Total Books";
    centerInfo.color = t.heading;
    centerInfo.labelColor = t.axis;

    upsertChart("status", "ana-chart-status", {
      type: "doughnut",
      data: {
        labels: ["Available", "Issued", "Overdue"],
        datasets: [{
          data: statusValues,
          backgroundColor: [t.success, t.accent, t.danger],
          borderColor: t.card,
          borderWidth: 2,
          hoverOffset: 4
        }]
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        cutout: "66%",
        animation: { duration: 320 },
        plugins: {
          legend: {
            position: "bottom",
            labels: {
              color: t.axis,
              boxWidth: 10,
              boxHeight: 10,
              usePointStyle: true,
              pointStyle: "circle",
              padding: 14,
              font: { family: UI_FONT, size: 11.5, weight: "500" }
            }
          },
          tooltip: Object.assign({}, tip, {
            callbacks: {
              label: function (ctx) {
                return ctx.label + ": " + ctx.parsed;
              }
            }
          })
        }
      },
      plugins: [centerText()]
    });

    /* ---- Chart D: top issued books (horizontal bars) --------------- */
    var topBooks = data.topBooks || [];
    markEmpty(els.cardTop, empty || topBooks.length === 0);
    upsertChart("top", "ana-chart-top", {
      type: "bar",
      data: {
        labels: topBooks.map(function (book) { return book.name; }),
        datasets: [{
          label: "Times issued",
          data: topBooks.map(function (book) { return book.count; }),
          backgroundColor: t.bar,
          borderRadius: 3,
          maxBarThickness: 16
        }]
      },
      options: {
        indexAxis: "y",
        responsive: true,
        maintainAspectRatio: false,
        animation: { duration: 320 },
        plugins: {
          legend: { display: false },
          tooltip: Object.assign({}, tip, {
            callbacks: {
              label: function (ctx) { return "Issued " + ctx.parsed.x + " time(s)"; }
            }
          })
        },
        scales: {
          x: Object.assign(axisTheme(t), {
            beginAtZero: true,
            ticks: { color: t.axis, precision: 0, font: { family: UI_FONT, size: 10.5, weight: "400" } }
          }),
          y: Object.assign(axisTheme(t), {
            grid: { display: false },
            ticks: {
              color: t.axis,
              font: { family: UI_FONT, size: 11, weight: "400" },
              autoSkip: false,
              callback: function (value) {
                var text = String(this.getLabelForValue(value));
                return text.length > 26 ? text.slice(0, 25) + "\u2026" : text;
              }
            }
          })
        }
      }
    });
  }

  /* ------------------------------------------------------------------ */
  /* Fetch + render                                                     */
  /* ------------------------------------------------------------------ */
  function load(selection) {
    if (!selection) { return; }
    state.from = selection.from;
    state.to = selection.to;

    state.requestId += 1;
    var requestId = state.requestId;

    clearError();
    setLoading(true);

    var url = "/api/analytics?from=" + encodeURIComponent(selection.from) +
              "&to=" + encodeURIComponent(selection.to);

    fetch(url, {
      method: "GET",
      headers: { "Accept": "application/json" },
      credentials: "same-origin",
      cache: "no-store"
    }).then(function (response) {
      return response.json().then(function (body) {
        return { ok: response.ok, status: response.status, body: body };
      }).catch(function () {
        return { ok: response.ok, status: response.status, body: null };
      });
    }).then(function (result) {
      if (requestId !== state.requestId) { return; }
      setLoading(false);

      if (!result.ok) {
        if (result.status === 401) {
          showError("Your session has expired. Refresh the page to sign in again.");
        } else {
          showError((result.body && result.body.error) ||
                    "Could not load analytics data.");
        }
        return;
      }
      state.data = result.body;
      renderSummary(result.body);
      renderCharts(result.body);
    }).catch(function () {
      if (requestId !== state.requestId) { return; }
      setLoading(false);
      showError("Could not load analytics data. Check your connection and try again.");
    });
  }

  function chooseRange(kind) {
    clearError();
    setActiveButton(kind);

    if (kind === "custom") {
      if (els.custom) { els.custom.classList.add("is-open"); }
      if (els.from && !els.from.value) { els.from.value = state.from || isoDate(todayDate()); }
      if (els.to && !els.to.value) { els.to.value = state.to || isoDate(todayDate()); }
      var selection = customSelection();
      if (selection) {
        state.range = "custom";
        updateRangeLabel("custom");
        load(selection);
      }
      return;
    }

    if (els.custom) { els.custom.classList.remove("is-open"); }
    state.range = kind;
    updateRangeLabel(kind);
    load(quickRange(kind));
  }

  function initInputBounds() {
    if (!els.from || !els.to) { return; }
    var today = todayDate();
    var min = isoDate(addDays(today, -365));
    var max = isoDate(today);
    [els.from, els.to].forEach(function (input) {
      input.min = min;
      input.max = max;
    });
  }

  function onCustomChange() {
    if (state.range !== "custom") { return; }
    clearError();
    var selection = customSelection();
    if (!selection) { return; }
    updateRangeLabel("custom");
    load(selection);
  }

  /* ------------------------------------------------------------------ */
  /* Wiring                                                             */
  /* ------------------------------------------------------------------ */
  for (var i = 0; i < els.buttons.length; i++) {
    (function (btn) {
      btn.addEventListener("click", function () {
        chooseRange(btn.getAttribute("data-range"));
      });
    })(els.buttons[i]);
  }

  if (els.from) { els.from.addEventListener("change", onCustomChange); }
  if (els.to) { els.to.addEventListener("change", onCustomChange); }

  initInputBounds();

  if (!hasChartJs) {
    showError("Charts could not load (Chart.js CDN unavailable). " +
              "The summary counts above are still live.");
    setLoading(false);
  } else {
    chooseRange("7d");
  }

  /* Theme toggle -> recolour charts from the cached data, no refetch. */
  if (hasChartJs && window.MutationObserver) {
    var observer = new MutationObserver(function () {
      if (state.data) { renderCharts(state.data); }
    });
    observer.observe(document.documentElement, {
      attributes: true,
      attributeFilter: ["data-theme"]
    });
  }
})();
