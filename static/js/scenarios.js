/* Visual Scenario Editor & Async Run Monitor — Release v1.4 */
(function () {
  "use strict";

  const ACTION_META = {
    tv_lg_wol: { label: "LG TV: Включить (WoL)", params: [] },
    tv_lg_power_off: { label: "LG TV: Выключить", params: [] },
    tv_lg_volume: { label: "LG TV: Громкость", params: [{ key: "action", label: "vol_up/vol_down/mute", defaultVal: "mute" }] },
    tv_samsung_key: { label: "Samsung TV: Кнопка пульта", params: [{ key: "key", label: "Код кнопки", defaultVal: "KEY_MUTE" }] },
    podkop_check: { label: "Podkop: Проверить статус VPN", params: [] },
    adblock_pause: { label: "Adblock: Пауза (мин)", params: [{ key: "minutes", label: "Минут (1-60)", type: "number", defaultVal: 15 }] },
    adblock_resume: { label: "Adblock: Возобновить", params: [] },
    diag_internet: { label: "Диагностика интернета", params: [] },
    backup_run: { label: "Создать бэкап роутера", params: [] },
    wol: { label: "Wake-on-LAN (ПК)", params: [{ key: "mac", label: "MAC (пусто = ПК по умолчанию)", defaultVal: "" }] },
  };

  const STEP_ICONS = {
    pending: "○",
    running: "●",
    ok: "✓",
    error: "✕",
    failed: "✕",
    canceled: "⊘",
    expired_before_start: "⏱",
    result_unknown: "?",
    skipped: "↷",
  };

  let cachedScenarios = [];
  let editingId = null;
  let draftSteps = [];
  let activeRunId = null;
  let runPollTimer = null;

  function _esc(s) {
    return typeof esc === "function"
      ? esc(s)
      : String(s ?? "").replace(/[&<>"']/g, function (c) { return ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", "\"": "&quot;", "'": "&#39;" })[c]; });
  }

  function _stopRunPoll() {
    clearTimeout(runPollTimer);
    runPollTimer = null;
  }

  async function loadAll() {
    await Promise.all([loadList(), loadRuns()]);
  }

  async function loadList() {
    const box = document.getElementById("scenarios-list");
    if (!box) return;
    try {
      const d = await api("/api/scenarios");
      cachedScenarios = d.scenarios || [];
      if (!cachedScenarios.length) {
        box.innerHTML = '<span class="card-sub">Сценариев пока нет — нажмите «+ Новый сценарий»</span>';
        return;
      }
      box.innerHTML = cachedScenarios.map(function (sc) {
        return '<div class="scenario-card"><div class="scenario-head">' +
          '<span><b>' + _esc(sc.icon || "⚡") + " " + _esc(sc.name) + '</b> <span class="card-sub">(' + (sc.steps || []).length + ' шаг.)</span></span>' +
          '<div class="row" style="gap:6px">' +
          '<button type="button" class="btn btn-primary btn-sm" data-sc-action="run" data-sc-id="' + sc.id + '">▶ Выполнить</button>' +
          '<button type="button" class="btn btn-ghost btn-sm" data-sc-action="edit" data-sc-id="' + sc.id + '">✎</button>' +
          '<button type="button" class="btn btn-danger btn-sm" data-sc-action="delete" data-sc-id="' + sc.id + '">✕</button>' +
          '</div></div><div class="card-sub">' + _esc(sc.description || "") + '</div></div>';
      }).join("");
    } catch (e) {
      box.innerHTML = '<span class="card-sub">Не удалось загрузить сценарии</span>';
    }
  }

  function openEditor(sc) {
    const panel = document.getElementById("scenarios-editor-panel");
    if (!panel) return;
    editingId = sc ? sc.id : null;
    draftSteps = sc && Array.isArray(sc.steps)
      ? sc.steps.map(function (s) { return { action: s.action, params: Object.assign({}, s.params || {}), timeout_sec: s.timeout_sec || 10 }; })
      : [{ action: "diag_internet", params: {}, timeout_sec: 10 }];

    const nameIn = document.getElementById("sc-edit-name");
    const descIn = document.getElementById("sc-edit-desc");
    const iconIn = document.getElementById("sc-edit-icon");
    if (nameIn) nameIn.value = sc ? sc.name : "";
    if (descIn) descIn.value = sc ? (sc.description || "") : "";
    if (iconIn) iconIn.value = sc ? (sc.icon || "⚡") : "⚡";

    panel.style.display = "block";
    renderDraftSteps();
  }

  function closeEditor() {
    const panel = document.getElementById("scenarios-editor-panel");
    if (panel) panel.style.display = "none";
    editingId = null;
  }

  function renderDraftSteps() {
    const box = document.getElementById("sc-edit-steps");
    if (!box) return;
    const keys = Object.keys(ACTION_META);
    box.innerHTML = draftSteps.map(function (st, idx) {
      const meta = ACTION_META[st.action] || { label: st.action, params: [] };
      const opts = keys.map(function (k) {
        return '<option value="' + _esc(k) + '"' + (k === st.action ? " selected" : "") + '>' + _esc(ACTION_META[k].label) + '</option>';
      }).join("");
      const paramInputs = (meta.params || []).map(function (p) {
        const val = st.params && st.params[p.key] !== undefined ? st.params[p.key] : (p.defaultVal ?? "");
        return '<input class="sc-param-input" data-step-idx="' + idx + '" data-param-key="' + _esc(p.key) + '" type="' + (p.type || "text") + '" value="' + _esc(val) + '" placeholder="' + _esc(p.label) + '">';
      }).join("");
      return '<div class="sc-step-row"><div class="row" style="gap:6px;flex-wrap:wrap">' +
        '<span class="badge badge-muted">' + (idx + 1) + '</span>' +
        '<select class="sc-action-select" data-step-idx="' + idx + '">' + opts + '</select>' +
        '<input class="sc-timeout-input" data-step-idx="' + idx + '" type="number" min="1" max="60" value="' + _esc(st.timeout_sec || 10) + '" title="Таймаут (с)" style="width:70px">' +
        '<button type="button" class="btn btn-ghost btn-sm" data-sc-action="move-up" data-step-idx="' + idx + '"' + (idx === 0 ? " disabled" : "") + '>▲</button>' +
        '<button type="button" class="btn btn-ghost btn-sm" data-sc-action="move-down" data-step-idx="' + idx + '"' + (idx === draftSteps.length - 1 ? " disabled" : "") + '>▼</button>' +
        '<button type="button" class="btn btn-danger btn-sm" data-sc-action="del-step" data-step-idx="' + idx + '"' + (draftSteps.length <= 1 ? " disabled" : "") + '>✕</button>' +
        '</div>' + (paramInputs ? ('<div class="row" style="gap:6px;margin-top:6px">' + paramInputs + '</div>') : "") + '</div>';
    }).join("");
  }

  async function saveDraft() {
    const nameEl = document.getElementById("sc-edit-name");
    const descEl = document.getElementById("sc-edit-desc");
    const iconEl = document.getElementById("sc-edit-icon");
    const name = (nameEl ? nameEl.value : "").trim();
    const description = (descEl ? descEl.value : "").trim();
    const icon = (iconEl ? iconEl.value : "⚡").trim() || "⚡";
    if (!name) {
      if (typeof toast === "function") toast("Укажите название сценария", true);
      return;
    }
    const payload = { name: name, description: description, icon: icon, steps: draftSteps };
    if (editingId) payload.id = editingId;
    try {
      await api("/api/scenarios", { method: "POST", body: JSON.stringify(payload) });
      if (typeof toast === "function") toast("Сценарий сохранён");
      closeEditor();
      loadList();
    } catch (e) {
      if (typeof toast === "function") toast("Ошибка сохранения: " + e.message, true);
    }
  }

  async function deleteScenario(id) {
    if (!confirm("Удалить этот сценарий?")) return;
    try {
      await api("/api/scenarios/" + id, { method: "DELETE" });
      if (typeof toast === "function") toast("Сценарий удалён");
      loadList();
    } catch (e) {
      if (typeof toast === "function") toast("Ошибка удаления: " + e.message, true);
    }
  }

  async function runAsync(id) {
    const st = document.getElementById("scenarios-status");
    if (st) st.textContent = "Запуск сценария…";
    try {
      const d = await api("/api/scenarios/" + id + "/run", {
        method: "POST",
        body: JSON.stringify({ async: true }),
      });
      const run = d.run || {};
      activeRunId = run.id || null;
      renderActiveRun(run);
      if (activeRunId && run.status === "running") {
        scheduleRunPoll();
      } else {
        loadRuns();
      }
    } catch (e) {
      if (st) st.textContent = "Ошибка запуска: " + e.message;
      if (typeof toast === "function") toast(e.message, true);
    }
  }

  function renderActiveRun(run) {
    const box = document.getElementById("scenario-run-monitor");
    const st = document.getElementById("scenarios-status");
    if (!box) return;
    if (!run) { box.style.display = "none"; return; }
    box.style.display = "block";

    const isRunning = run.status === "running";
    if (st) st.textContent = "Сценарий «" + (run.scenario_name || "") + "»: " + run.status;

    const stepsHtml = (run.steps_status || []).map(function (s) {
      const effStatus = s.outcome === "result_unknown" ? "result_unknown" : s.status;
      const ico = STEP_ICONS[effStatus] || "•";
      const lbl = (ACTION_META[s.action] && ACTION_META[s.action].label) || s.action;
      return '<div class="sc-run-step"><span>' + ico + ' <b>' + _esc(lbl) + '</b></span><span class="card-sub">' + _esc(s.message || effStatus) + '</span></div>';
    }).join("");

    const stopBtn = isRunning ? ('<button type="button" class="btn btn-danger btn-sm" data-sc-action="cancel-run" data-run-id="' + _esc(run.id) + '">⏹ Остановить</button>') : "";
    box.innerHTML = '<div class="card" style="padding:12px"><div class="row" style="justify-content:space-between;align-items:center">' +
      '<b>Выполнение: ' + _esc(run.scenario_name || run.id) + ' (' + _esc(run.status) + ')</b>' + stopBtn +
      '</div><div style="margin-top:8px">' + stepsHtml + '</div></div>';
  }

  function scheduleRunPoll() {
    _stopRunPoll();
    if (!activeRunId || document.hidden) return;
    runPollTimer = setTimeout(async function () {
      if (!activeRunId || document.hidden) return;
      try {
        const d = await api("/api/scenarios/runs/" + encodeURIComponent(activeRunId));
        const run = d.run;
        renderActiveRun(run);
        if (run && run.status === "running") {
          scheduleRunPoll();
        } else {
          activeRunId = null;
          loadRuns();
        }
      } catch (_) {
        _stopRunPoll();
      }
    }, 1200);
  }

  async function cancelActiveRun(runId) {
    try {
      await api("/api/scenarios/runs/" + encodeURIComponent(runId) + "/cancel", { method: "POST", body: JSON.stringify({}) });
      if (typeof toast === "function") toast("Запрос на остановку отправлен");
      if (activeRunId === runId) scheduleRunPoll();
    } catch (e) {
      if (typeof toast === "function") toast("Ошибка отмены: " + e.message, true);
    }
  }

  async function loadRuns() {
    const box = document.getElementById("scenario-runs-list");
    if (!box) return;
    try {
      const d = await api("/api/scenarios/runs?limit=8");
      const runs = d.runs || [];
      if (!runs.length) {
        box.innerHTML = '<div class="card-sub">Запусков пока не было</div>';
        return;
      }
      box.innerHTML = runs.map(function (r) {
        const bCls = r.status === "ok" ? "badge-green" : r.status === "running" ? "badge-amber" : "badge-red";
        return '<div class="sc-history-row"><span class="badge ' + bCls + '">' + _esc(r.status) + '</span>' +
          '<span><b>' + _esc(r.scenario_name) + '</b></span><span class="card-sub">' + _esc(r.started_at || "") + '</span>' +
          (r.error ? ('<span class="card-sub">' + _esc(r.error) + '</span>') : "") + '</div>';
      }).join("");
    } catch (_) {}
  }

  document.addEventListener("click", function (e) {
    const el = e.target.closest("[data-sc-action]");
    if (!el) return;
    const act = el.dataset.scAction;
    const id = Number(el.dataset.scId || 0);
    const idx = Number(el.dataset.stepIdx || 0);
    if (act === "new") openEditor(null);
    else if (act === "edit") openEditor(cachedScenarios.find(function (x) { return x.id === id; }) || null);
    else if (act === "delete") deleteScenario(id);
    else if (act === "run") runAsync(id);
    else if (act === "save") saveDraft();
    else if (act === "close-editor") closeEditor();
    else if (act === "add-step") {
      if (draftSteps.length < 15) { draftSteps.push({ action: "diag_internet", params: {}, timeout_sec: 10 }); renderDraftSteps(); }
    } else if (act === "del-step" && draftSteps.length > 1) {
      draftSteps.splice(idx, 1); renderDraftSteps();
    } else if (act === "move-up" && idx > 0) {
      const t = draftSteps[idx - 1]; draftSteps[idx - 1] = draftSteps[idx]; draftSteps[idx] = t; renderDraftSteps();
    } else if (act === "move-down" && idx < draftSteps.length - 1) {
      const t = draftSteps[idx]; draftSteps[idx] = draftSteps[idx + 1]; draftSteps[idx + 1] = t; renderDraftSteps();
    } else if (act === "cancel-run") {
      cancelActiveRun(el.dataset.runId || "");
    }
  });

  document.addEventListener("change", function (e) {
    if (e.target.classList.contains("sc-action-select")) {
      const idx = Number(e.target.dataset.stepIdx || 0);
      if (draftSteps[idx]) { draftSteps[idx].action = e.target.value; draftSteps[idx].params = {}; renderDraftSteps(); }
    } else if (e.target.classList.contains("sc-timeout-input")) {
      const idx = Number(e.target.dataset.stepIdx || 0);
      if (draftSteps[idx]) draftSteps[idx].timeout_sec = Math.max(1, Math.min(60, Number(e.target.value || 10)));
    } else if (e.target.classList.contains("sc-param-input")) {
      const idx = Number(e.target.dataset.stepIdx || 0);
      const key = e.target.dataset.paramKey;
      if (draftSteps[idx] && key) {
        draftSteps[idx].params[key] = e.target.type === "number" ? Number(e.target.value) : e.target.value;
      }
    }
  });

  document.addEventListener("visibilitychange", function () {
    if (document.hidden) _stopRunPoll();
    else if (activeRunId) scheduleRunPoll();
  });

  window.ScenariosUI = { load: loadAll, loadList: loadList, loadRuns: loadRuns };
})();