/* Network Quality Report («Качество интернета») — Release v1.4 */
(function () {
  "use strict";

  let currentRange = "24h";
  let availChart = null;
  let pingQChart = null;

  function _esc(s) {
    return typeof esc === "function"
      ? esc(s)
      : String(s ?? "").replace(/[&<>"']/g, function (c) { return ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", "\"": "&quot;", "'": "&#39;" })[c]; });
  }

  function _destroyCharts() {
    if (availChart) { try { availChart.destroy(); } catch (_) {} availChart = null; }
    if (pingQChart) { try { pingQChart.destroy(); } catch (_) {} pingQChart = null; }
  }

  async function loadNetworkQuality(range) {
    currentRange = range || currentRange || "24h";
    document.querySelectorAll("[data-q-range]").forEach(function (b) {
      b.classList.toggle("btn-primary", b.dataset.qRange === currentRange);
      b.classList.toggle("btn-ghost", b.dataset.qRange !== currentRange);
    });

    const emptyEl = document.getElementById("quality-empty-state");
    const contentEl = document.getElementById("quality-content");
    try {
      const d = await api("/api/reports/network/series?range=" + encodeURIComponent(currentRange));
      const s = d.summary || {};

      const setTxt = function (id, v) { const el = document.getElementById(id); if (el) el.textContent = v; };
      setTxt("q-avail", s.observed_availability_pct != null ? (s.observed_availability_pct + "%") : "—");
      setTxt("q-avail-sub", "Успешных проверок: " + (s.checks_ok || 0) + " из " + ((s.checks_ok || 0) + (s.checks_fail || 0)));
      setTxt("q-outages", String(s.outage_count ?? 0));
      setTxt("q-outages-sub", s.longest_outage_sec > 0 ? ("Макс. обрыв: " + Math.round(s.longest_outage_sec) + " с") : "Подтверждённых обрывов нет");
      setTxt("q-gap", (s.unobserved_gap_minutes ?? 0) + " мин");
      setTxt("q-ping", s.avg_ping_ms != null ? (s.avg_ping_ms + " мс") : "—");
      setTxt("q-ping-sub", s.ping_samples > 0 ? ("Замеров: " + s.ping_samples) : "Ожидание замеров монитора");

      if (!d.has_data) {
        if (emptyEl) emptyEl.style.display = "block";
        if (contentEl) contentEl.style.display = "none";
        _destroyCharts();
      } else {
        if (emptyEl) emptyEl.style.display = "none";
        if (contentEl) contentEl.style.display = "block";
        _renderCharts(d.series || []);
      }

      _renderHeatmap(d.heatmap || []);
      _renderIncidents(d.recent_incidents || []);
    } catch (e) {
      if (typeof toast === "function") toast("Ошибка отчёта качества сети: " + e.message, true);
    }
  }

  function _renderCharts(series) {
    if (typeof Chart === "undefined") return;
    _destroyCharts();

    const labels = series.map(function (x) { return x.label; });
    const availVals = series.map(function (x) { return x.availability_pct; });
    const pingVals = series.map(function (x) { return x.avg_ping_ms; });
    const commonOpts = {
      responsive: true,
      maintainAspectRatio: false,
      animation: false,
      plugins: { legend: { labels: { color: "#94a3b8", boxWidth: 12 } } },
      scales: {
        x: { ticks: { color: "#64748b", maxTicksLimit: 8 }, grid: { color: "rgba(255,255,255,0.04)" } },
        y: { ticks: { color: "#64748b" }, grid: { color: "rgba(255,255,255,0.06)" }, beginAtZero: true },
      },
    };

    const cAvail = document.getElementById("chart-q-avail");
    if (cAvail) {
      availChart = new Chart(cAvail, {
        type: "bar",
        data: {
          labels: labels,
          datasets: [{
            label: "Успешные проверки (%)",
            data: availVals,
            backgroundColor: series.map(function (x) {
              return x.status === "outage" ? "#f87171" : x.status === "degraded" ? "#fbbf24" : x.status === "ok" ? "#34d399" : "#334155";
            }),
          }],
        },
        options: Object.assign({}, commonOpts, { scales: Object.assign({}, commonOpts.scales, { y: Object.assign({}, commonOpts.scales.y, { max: 100 }) }) }),
      });
    }

    const cPing = document.getElementById("chart-q-ping");
    if (cPing) {
      pingQChart = new Chart(cPing, {
        type: "line",
        data: {
          labels: labels,
          datasets: [{
            label: "Средний ping WAN (мс)",
            data: pingVals,
            borderColor: "#38bdf8",
            backgroundColor: "rgba(56,189,248,0.12)",
            fill: true,
            spanGaps: true,
            tension: 0.25,
            pointRadius: 2,
          }],
        },
        options: commonOpts,
      });
    }
  }

  function _renderHeatmap(heatmap) {
    const box = document.getElementById("quality-heatmap");
    if (!box) return;
    if (!heatmap.length) {
      box.innerHTML = '<div class="card-sub">Нет данных для тепловой карты</div>';
      return;
    }
    box.innerHTML = heatmap.map(function (day) {
      const cells = (day.cells || []).map(function (c) {
        const cls = "hm-" + (c.status || "unobserved");
        const hh = String(c.hour).padStart(2, "0");
        const tip = day.date + " " + hh + ":00 — " + (c.status === "unobserved" ? "нет наблюдений" : ("проверок OK: " + c.availability_pct + "%")) + (c.outage_count ? (", обрывов: " + c.outage_count) : "");
        return '<span class="hm-cell ' + cls + '" title="' + _esc(tip) + '"></span>';
      }).join("");
      return '<div class="hm-row"><span class="hm-date">' + _esc(day.date) + '</span><div class="hm-cells">' + cells + '</div></div>';
    }).join("");
  }

  function _renderIncidents(incidents) {
    const el = document.getElementById("quality-incidents");
    if (!el) return;
    if (!incidents.length) {
      el.innerHTML = '<div class="card-sub">Подтверждённых инцидентов сети пока нет</div>';
      return;
    }
    el.innerHTML = incidents.map(function (ev) {
      const bCls = ev.severity === "error" ? "badge-red" : ev.severity === "warning" ? "badge-amber" : "badge-muted";
      return '<div class="incident-row"><span class="badge ' + bCls + '">' + _esc(ev.category || "net") + '</span>' +
        '<div><div><b>' + _esc(ev.title || "Событие") + '</b> <span class="card-sub">' + _esc(ev.ts || "") + '</span></div>' +
        '<div class="card-sub">' + _esc(ev.details || "") + '</div></div></div>';
    }).join("");
  }

  document.addEventListener("click", function (e) {
    const btn = e.target.closest("[data-q-range]");
    if (!btn) return;
    loadNetworkQuality(btn.dataset.qRange || "24h");
  });

  window.NetworkQuality = { load: loadNetworkQuality };
})();