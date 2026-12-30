/* Home Pulse («Пульс дома») — Release v1.4 */
(function () {
  "use strict";

  const STATE_META = {
    ok: { cls: "pulse-ok", icon: "🟢", badge: "badge-green" },
    degraded: { cls: "pulse-degraded", icon: "🟡", badge: "badge-amber" },
    offline: { cls: "pulse-offline", icon: "🔴", badge: "badge-red" },
    unknown: { cls: "pulse-unknown", icon: "⚪", badge: "badge-muted" },
  };

  const COMP_NAMES = {
    router: "Роутер",
    wan: "Интернет",
    podkop: "Podkop",
    dns: "DNS",
    wifi: "Wi-Fi",
    backup: "Бэкап",
    monitor: "Монитор",
    notifications: "Telegram",
    tv: "Телевизоры",
  };

  function _esc(s) {
    return typeof esc === "function"
      ? esc(s)
      : String(s ?? "").replace(/[&<>"']/g, function (c) { return ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", "\"": "&quot;", "'": "&#39;" })[c]; });
  }

  function _fmtAge(sec) {
    if (sec === null || sec === undefined) return "нет замеров";
    if (sec < 60) return Math.max(0, Math.round(sec)) + " с назад";
    if (sec < 3600) return Math.round(sec / 60) + " мин назад";
    if (sec < 86400) return Math.round(sec / 3600) + " ч назад";
    return Math.round(sec / 86400) + " дн. назад";
  }

  async function loadHomeSummary(signal) {
    const card = document.getElementById("home-pulse-card");
    if (!card) return;
    try {
      const d = await api("/api/home/summary", signal ? { signal: signal } : {});
      const st = STATE_META[d.state] || STATE_META.unknown;
      card.className = "card pulse-card " + st.cls;

      const titleEl = document.getElementById("pulse-headline");
      const ageEl = document.getElementById("pulse-updated");
      const gridEl = document.getElementById("pulse-components");
      const issuesEl = document.getElementById("pulse-issues");
      const qEl = document.getElementById("pulse-q24");

      if (titleEl) titleEl.textContent = st.icon + " " + (d.summary || "Состояние дома");
      if (ageEl) ageEl.textContent = d.age_seconds != null ? ("Обновлено " + _fmtAge(d.age_seconds)) : ("Снимок: " + (d.updated_at || "—"));

      if (gridEl && d.components) {
        const order = ["router", "wan", "wifi", "podkop", "dns", "backup", "tv"];
        gridEl.innerHTML = order
          .filter(function (k) { return d.components[k]; })
          .map(function (k) {
            const c = d.components[k];
            const cm = STATE_META[c.state] || STATE_META.unknown;
            const tab = c.tab || "overview";
            return '<button type="button" class="pulse-chip" data-pulse-tab="' + _esc(tab) + '" title="' + _esc(c.detail || "") + '">' +
              '<span class="pulse-chip-name">' + _esc(COMP_NAMES[k] || k) + '</span>' +
              '<span class="badge ' + cm.badge + '">' + _esc(c.label || "—") + '</span></button>';
          })
          .join("");
      }

      if (issuesEl) {
        const list = d.issues || [];
        if (!list.length) {
          issuesEl.style.display = "none";
          issuesEl.innerHTML = "";
        } else {
          issuesEl.style.display = "flex";
          issuesEl.innerHTML = list
            .map(function (it) {
              return '<button type="button" class="pulse-issue-btn" data-pulse-tab="' + _esc(it.tab || "overview") + '">' +
                '<span>⚠ ' + _esc(it.title) + '</span>' +
                '<span class="card-sub">' + _esc(it.detail || "") + '</span></button>';
            })
            .join("");
        }
      }

      if (qEl) {
        const q = d.quality_24h;
        if (q && (q.checks_ok + q.checks_fail) > 0) {
          const outTxt = q.outage_count > 0 ? ("обрывов: " + q.outage_count) : "без обрывов";
          qEl.textContent = "За 24 ч: успешных проверок " + (q.availability_pct ?? "—") + "% (" + outTxt + ")";
        } else {
          qEl.textContent = "За 24 ч: накопление статистики наблюдений";
        }
      }
    } catch (e) {
      if (signal) throw e;
    }
  }

  document.addEventListener("click", function (e) {
    const btn = e.target.closest("[data-pulse-tab]");
    if (!btn) return;
    const tab = btn.dataset.pulseTab;
    if (tab && typeof switchTab === "function") switchTab(tab);
  });

  window.HomePulse = { load: loadHomeSummary };
})();