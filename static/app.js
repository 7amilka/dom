let activeTab = "overview";
let interceptState = true;
let sysChart = null, wanChart = null, pingChart = null, speedChart = null;
const sysLabels = [], cpuData = [], ramData = [], wanRxData = [], wanTxData = [];
const pingLabels = [], pingRouter = [], pingIsp = [], pingYa = [], pingCf = [];

const TAB_TITLES = {
  overview: "Обзор сети",
  devices: "Устройства и Static DHCP",
  podkop: "Центр управления Podkop (VPN)",
  adblock: "adblock-fast и Intercept-DNS",
  controls: "Управление техникой",
  quality: "Качество интернета",
  network: "Пинг-монитор и Speedtest",
  backups: "Центр бэкапов роутера",
  topology: "Интерактивная карта сети",
  tv: "Пульт ТВ (LG webOS + Samsung)",
  telegram: "Уведомления Telegram",
  diag: "Диагностика и логи",
};

function toast(msg, isErr = false) {
  const el = document.getElementById("toast");
  el.textContent = msg;
  el.style.borderColor = isErr ? "rgba(251,113,133,0.6)" : "rgba(56,189,248,0.45)";
  el.style.display = "block";
  clearTimeout(window._toastTimer);
  window._toastTimer = setTimeout(() => { el.style.display = "none"; }, 3500);
}

let CSRF_TOKEN = document.querySelector('meta[name="csrf-token"]')?.getAttribute("content") || "";

async function api(url, opts = {}) {
  const method = (opts.method || "GET").toUpperCase();
  const headers = { "Content-Type": "application/json", ...(opts.headers || {}) };
  if (["POST", "PUT", "DELETE", "PATCH"].includes(method) && CSRF_TOKEN) {
    headers["X-CSRF-Token"] = CSRF_TOKEN;
  }
  const fetchOpts = { ...opts, headers };
  if (["POST", "PUT", "DELETE", "PATCH"].includes(method) && fetchOpts.body === undefined) {
    fetchOpts.body = "{}";
  }
  const res = await fetch(url, fetchOpts);
  if (res.status === 401) {
    location.href = "/login";
    throw new Error("Unauthorized");
  }
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || "Ошибка запроса");
  return data;
}

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, c => ({ "&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;" }[c]));
}

function updateFreshnessIndicator(data) {
  const el = document.getElementById("data-freshness-badge");
  if (!el || !data) return;
  const stale = !!data.stale;
  const age = typeof data.snapshot_age_seconds === "number" ? Math.round(data.snapshot_age_seconds) : 0;
  el.classList.toggle("stale", stale);
  if (stale) {
    el.textContent = age > 0 ? `Устарело (${age} с)` : "Устаревшие данные";
  } else if (age > 2) {
    el.textContent = `Данные: ${age} с назад`;
  } else {
    el.textContent = "Актуально";
  }
}

const pollManager = {
  _inflight: new Map(),
  _controllers: new Map(),
  _timer: null,
  _backoffMs: 5000,
  _baseMs: 5000,
  _maxMs: 30000,

  async run(key, fn) {
    if (this._inflight.has(key)) return;
    const ctrl = new AbortController();
    this._controllers.set(key, ctrl);
    const p = (async () => {
      try {
        await fn(ctrl.signal);
        this._backoffMs = this._baseMs;
      } catch (e) {
        if (e && e.name === "AbortError") return;
        this._backoffMs = Math.min(this._maxMs, this._backoffMs * 2);
      } finally {
        if (this._inflight.get(key) === p) this._inflight.delete(key);
        if (this._controllers.get(key) === ctrl) this._controllers.delete(key);
      }
    })();
    this._inflight.set(key, p);
    return p;
  },

  abortAll() {
    for (const ctrl of this._controllers.values()) {
      try { ctrl.abort(); } catch (_) {}
    }
    this._controllers.clear();
    this._inflight.clear();
  },

  scheduleNext() {
    clearTimeout(this._timer);
    if (document.hidden) return;
    this._timer = setTimeout(async () => {
      if (document.hidden) return;
      if (activeTab === "overview") await this.run("router_stats", sig => loadRouterStats(sig));
      else if (activeTab === "network") await this.run("ping", sig => pollPing(sig));
      else if (activeTab === "topology") await this.run("topology", sig => loadTopology(sig));
      this.scheduleNext();
    }, this._backoffMs);
  },

  start() {
    this.scheduleNext();
    document.addEventListener("visibilitychange", () => {
      if (document.hidden) {
        clearTimeout(this._timer);
        this.abortAll();
      } else {
        this._backoffMs = this._baseMs;
        refreshCurrentTab();
        this.scheduleNext();
      }
    });
  },
};

function switchTab(tab) {
  pollManager.abortAll();
  activeTab = tab;
  document.querySelectorAll(".tab-section").forEach(s => s.classList.toggle("active", s.id === "tab-" + tab));
  document.querySelectorAll(".nav-btn").forEach(b => b.classList.toggle("active", b.dataset.tab === tab));
  document.getElementById("page-title").textContent = TAB_TITLES[tab] || "Домашняя сеть";
  refreshCurrentTab();
  pollManager.scheduleNext();
}

function refreshCurrentTab() {
  if (activeTab === "overview") { if (window.HomePulse) pollManager.run("home_summary", sig => window.HomePulse.load(sig)); pollManager.run("router_stats", sig => loadRouterStats(sig)); loadServices(); loadDevicesCountOnly(); loadScenarios(); }
  else if (activeTab === "quality") { if (window.NetworkQuality) window.NetworkQuality.load(); }
  else if (activeTab === "devices") { loadDevices(); loadStaticDhcp(); loadDeviceHistory(); }
  else if (activeTab === "topology") { pollManager.run("topology", sig => loadTopology(sig)); }
  else if (activeTab === "tv") { loadTvStatus(); }
  else if (activeTab === "telegram") { loadTelegram(); }
  else if (activeTab === "podkop") { loadPodkop(); }
  else if (activeTab === "adblock") { loadAdblock(); }
  else if (activeTab === "controls") { loadControls(); }
  else if (activeTab === "network") { pollManager.run("ping", sig => pollPing(sig)); loadSpeedtestHistory(); }
  else if (activeTab === "backups") { loadBackups(); }
  else if (activeTab === "diag") { loadLogs("all"); }
}

function initCharts() {
  if (typeof Chart === "undefined") return;
  const commonOpts = {
    responsive: true,
    maintainAspectRatio: false,
    animation: false,
    plugins: { legend: { labels: { color: "#94a3b8", boxWidth: 12 } } },
    scales: {
      x: { ticks: { color: "#64748b", maxTicksLimit: 6 }, grid: { color: "rgba(255,255,255,0.04)" } },
      y: { ticks: { color: "#64748b" }, grid: { color: "rgba(255,255,255,0.06)" }, beginAtZero: true },
    },
  };

  sysChart = new Chart(document.getElementById("chart-sys"), {
    type: "line",
    data: {
      labels: sysLabels,
      datasets: [
        { label: "CPU %", data: cpuData, borderColor: "#38bdf8", backgroundColor: "rgba(56,189,248,0.12)", fill: true, tension: 0.3, pointRadius: 1 },
        { label: "ОЗУ %", data: ramData, borderColor: "#a78bfa", backgroundColor: "rgba(167,139,250,0.10)", fill: true, tension: 0.3, pointRadius: 1 },
      ],
    },
    options: { ...commonOpts, scales: { ...commonOpts.scales, y: { ...commonOpts.scales.y, max: 100 } } },
  });

  wanChart = new Chart(document.getElementById("chart-wan"), {
    type: "line",
    data: {
      labels: sysLabels,
      datasets: [
        { label: "Приём (RX, КиБ/с)", data: wanRxData, borderColor: "#34d399", backgroundColor: "rgba(52,211,153,0.12)", fill: true, tension: 0.3, pointRadius: 1 },
        { label: "Отдача (TX, КиБ/с)", data: wanTxData, borderColor: "#fbbf24", backgroundColor: "rgba(251,191,36,0.08)", fill: true, tension: 0.3, pointRadius: 1 },
      ],
    },
    options: {
      ...commonOpts,
      scales: {
        ...commonOpts.scales,
        y: { ...commonOpts.scales.y, title: { display: true, text: "КиБ/с", color: "#64748b" } },
      },
    },
  });

  pingChart = new Chart(document.getElementById("chart-ping"), {
    type: "line",
    data: {
      labels: pingLabels,
      datasets: [
        { label: "Роутер", data: pingRouter, borderColor: "#34d399", tension: 0.25, pointRadius: 2 },
        { label: "Провайдер", data: pingIsp, borderColor: "#38bdf8", tension: 0.25, pointRadius: 2 },
        { label: "ya.ru", data: pingYa, borderColor: "#fbbf24", tension: 0.25, pointRadius: 2 },
        { label: "1.1.1.1", data: pingCf, borderColor: "#a78bfa", tension: 0.25, pointRadius: 2 },
      ],
    },
    options: commonOpts,
  });

  speedChart = new Chart(document.getElementById("chart-speed"), {
    type: "bar",
    data: {
      labels: [],
      datasets: [
        { label: "Загрузка (Мбит/с)", data: [], backgroundColor: "rgba(56,189,248,0.75)", borderRadius: 6 },
        { label: "Отдача (Мбит/с)", data: [], backgroundColor: "rgba(167,139,250,0.75)", borderRadius: 6 },
      ],
    },
    options: commonOpts,
  });
}

// ---- ROUTER STATS ----
function updateMonitorPill(h) {
  const pill = document.getElementById("monitor-pill");
  if (!pill || !h) return;
  if (h.monitor_ok) {
    const age = h.age_sec != null ? ` · ${h.age_sec}с` : "";
    pill.innerHTML = `<span class="dot" style="background:#34d399"></span> Монитор: OK${age}`;
    pill.title = "Фоновый монитор работает штатно";
  } else if (h.last_monitor_error) {
    pill.innerHTML = '<span class="dot" style="background:#fb7185"></span> Монитор: ошибка';
    pill.title = h.last_monitor_error;
  } else {
    pill.innerHTML = '<span class="dot" style="background:#fbbf24"></span> Монитор: запуск…';
    pill.title = "Ожидание первого цикла мониторинга";
  }
}

async function loadRouterStats(signal = undefined) {
  try {
    const d = await api("/api/router/stats", signal ? { signal } : {});
    updateFreshnessIndicator(d);
    const rx = d.wan_rx_kib_s ?? d.wan_rx_kbps ?? 0;
    const tx = d.wan_tx_kib_s ?? d.wan_tx_kbps ?? 0;
    document.getElementById("kpi-cpu").textContent = d.cpu_pct + "%";
    document.getElementById("kpi-load").textContent = "Load: " + (d.loadavg || []).join(" / ");
    document.getElementById("kpi-ram").textContent = d.mem_used_mb + " / " + d.mem_total_mb + " МБ";
    document.getElementById("kpi-ram-sub").textContent = "Занято: " + d.mem_pct + "%";
    document.getElementById("kpi-flash").textContent = d.overlay_free_mb + " МБ свободно";
    document.getElementById("kpi-uptime").textContent = "Аптайм: " + d.uptime_str;
    document.getElementById("wan-speed-now").textContent = `Приём: ${rx} КиБ/с · Отдача: ${tx} КиБ/с`;
    updateMonitorPill(d.health);

    if (Array.isArray(d.history) && d.history.length) {
      sysLabels.length = 0; cpuData.length = 0; ramData.length = 0; wanRxData.length = 0; wanTxData.length = 0;
      for (const s of d.history) {
        sysLabels.push(s.timestamp);
        cpuData.push(s.cpu_pct);
        ramData.push(s.mem_pct);
        wanRxData.push(s.wan_rx_kib_s ?? 0);
        wanTxData.push(s.wan_tx_kib_s ?? 0);
      }
    } else {
      sysLabels.push(d.timestamp);
      cpuData.push(d.cpu_pct);
      ramData.push(d.mem_pct);
      wanRxData.push(rx);
      wanTxData.push(tx);
      if (sysLabels.length > 24) { sysLabels.shift(); cpuData.shift(); ramData.shift(); wanRxData.shift(); wanTxData.shift(); }
    }
    if (sysChart) sysChart.update();
    if (wanChart) wanChart.update();
  } catch (e) {
    if (signal) throw e;
  }
}

// ---- SERVICES ----
async function loadServices() {
  try {
    const d = await api("/api/services");
    const grid = document.getElementById("services-grid");
    grid.innerHTML = d.services.map(s => {
      const badge = s.online ? '<span class="badge badge-green">Онлайн</span>' : '<span class="badge badge-muted">Офлайн</span>';
      if (s.copy_text) {
        return `<div class="service-tile" data-action="copy-text" data-copy="${esc(s.copy_text)}" style="cursor:pointer">
          <div><div class="service-name">${esc(s.name)}</div><div class="service-sub">${esc(s.subtitle)}</div></div>
          ${badge}
        </div>`;
      }
      return `<a class="service-tile" href="${esc(s.url)}" target="_blank" rel="noopener">
        <div><div class="service-name">${esc(s.name)}</div><div class="service-sub">${esc(s.subtitle)}</div></div>
        ${badge}
      </a>`;
    }).join("");
  } catch (e) {}
}

// ---- DEVICES & STATIC DHCP ----
async function loadDevicesCountOnly() {
  try {
    const d = await api("/api/devices");
    document.getElementById("kpi-devices").textContent = d.online_count + " / " + d.total;
    document.getElementById("kpi-unknown").textContent = d.unknown_count ? `Новых: ${d.unknown_count} ⚠️` : "Неизвестных нет";
    const nb = document.getElementById("nav-unknown-badge");
    if (d.unknown_count > 0) { nb.textContent = d.unknown_count; nb.style.display = "inline-block"; }
    else { nb.style.display = "none"; }
  } catch (e) {}
}

async function loadDevices() {
  try {
    const d = await api("/api/devices");
    document.getElementById("devices-summary").textContent = `Онлайн: ${d.online_count} из ${d.total} · Неизвестных: ${d.unknown_count}`;
    const nb = document.getElementById("nav-unknown-badge");
    if (d.unknown_count > 0) { nb.textContent = d.unknown_count; nb.style.display = "inline-block"; }
    else { nb.style.display = "none"; }

    document.getElementById("devices-tbody").innerHTML = d.devices.map(dev => {
      const st = dev.unknown
        ? '<span class="badge badge-red">Новое / чужое?</span>'
        : (dev.online ? '<span class="badge badge-green">Онлайн</span>' : '<span class="badge badge-muted">Офлайн</span>');
      const sig = dev.signal !== null ? ` · ${dev.signal} dBm` : "";
      const bandBadge = dev.band.includes("5") ? "badge-cyan" : (dev.band.includes("2.4") ? "badge-violet" : "badge-muted");
      const pinBtn = !dev.is_static
        ? `<button class="btn btn-ghost btn-sm" data-action="pin-device" data-mac="${esc(dev.mac)}" data-ip="${esc(dev.ip)}" data-name="${esc(dev.name === 'Неизвестное устройство' ? '' : dev.name)}">Закрепить</button>`
        : '<span class="badge badge-cyan">Статик</span>';
      const knownBtn = `<button class="btn btn-ghost btn-sm" data-action="edit-meta" data-mac="${esc(dev.mac)}" data-known="${dev.known ? '1' : '0'}" data-note="${esc(dev.note || '')}" data-icon="${esc(dev.icon || '')}" title="Метка / Известное">${dev.known ? '✅' : '✏️'}</button>`;
      const iconHtml = dev.icon ? `<span style="margin-right:4px">${esc(dev.icon)}</span>` : "";
      const noteHtml = dev.note ? `<div class="card-sub">${esc(dev.note)}</div>` : "";
      return `<tr class="${dev.unknown ? 'row-unknown' : ''}">
        <td>${st}</td>
        <td>${iconHtml}<strong>${esc(dev.name)}</strong>${dev.lan_domain ? `<div class="card-sub mono">${esc(dev.lan_domain)}</div>` : ""}${noteHtml}</td>
        <td class="mono">${esc(dev.ip || "—")}</td>
        <td>
          <div class="mono">${esc(dev.mac)}</div>
          <div class="card-sub">${dev.is_private_mac ? '<span class="badge badge-amber">Приватный MAC</span>' : esc(dev.vendor || "—")}</div>
        </td>
        <td><span class="badge ${bandBadge}">${esc(dev.band)}${sig}</span></td>
        <td class="card-sub">Был: ${esc(dev.last_seen || "—")}<br>Впервые: ${esc(dev.first_seen || "—")}</td>
        <td><div class="row" style="gap:4px;flex-wrap:nowrap">${pinBtn}${knownBtn}</div></td>
      </tr>`;
    }).join("");
  } catch (e) { toast(e.message, true); }
}

async function loadStaticDhcp() {
  try {
    const d = await api("/api/dhcp/static");
    document.getElementById("static-dhcp-tbody").innerHTML = d.hosts.map(h => `<tr>
      <td><strong>${esc(h.name)}.lan</strong></td>
      <td class="mono">${esc(h.ip)}</td>
      <td class="mono">${esc(h.mac)}</td>
      <td class="mono">${esc(h.section)}</td>
      <td><button class="btn btn-danger btn-sm" data-action="delete-static" data-section="${esc(h.section)}">Удалить</button></td>
    </tr>`).join("");
  } catch (e) {}
}

function openPinModal(mac = "", ip = "", name = "") {
  document.getElementById("pin-mac").value = mac;
  document.getElementById("pin-ip").value = ip;
  document.getElementById("pin-name").value = name.replace(/[^a-zA-Z0-9_-]/g, "");
  document.getElementById("modal-pin").classList.add("open");
}

async function submitPinDevice() {
  try {
    await api("/api/dhcp/static", {
      method: "POST",
      body: JSON.stringify({
        name: document.getElementById("pin-name").value.trim(),
        mac: document.getElementById("pin-mac").value.trim(),
        ip: document.getElementById("pin-ip").value.trim(),
      }),
    });
    closeModal("modal-pin");
    toast("Адрес закреплён и dnsmasq перезагружен");
    loadDevices(); loadStaticDhcp();
  } catch (e) { toast(e.message, true); }
}

async function deleteStaticHost(section) {
  if (!confirm(`Удалить статическую запись "${section}"?`)) return;
  try {
    await api("/api/dhcp/static/" + encodeURIComponent(section), { method: "DELETE" });
    toast("Запись удалена");
    loadDevices(); loadStaticDhcp();
  } catch (e) { toast(e.message, true); }
}

// ---- PODKOP ----
async function loadPodkop() {
  try {
    const d = await api("/api/podkop/status");
    const b = document.getElementById("podkop-badge");
    b.className = "badge " + (d.running ? "badge-green" : "badge-red");
    b.textContent = d.running ? "Работает (sing-box)" : "Остановлен";
    document.getElementById("podkop-meta").textContent = `Режим: ${d.connection_type} · PID: ${d.pids.join(", ") || "нет"} · Доменов в списке: ${d.user_domains.length}`;
    document.getElementById("podkop-community").innerHTML = d.community_lists.map(c => `<span class="chip">${esc(c)}</span>`).join("");
    document.getElementById("podkop-domains").innerHTML = d.user_domains.map(dom =>
      `<span class="chip">${esc(dom)} <button data-action="remove-podkop-domain" data-domain="${esc(dom)}" title="Удалить">×</button></span>`
    ).join("");
  } catch (e) { toast(e.message, true); }
}

async function checkPodkopDomain() {
  const dom = document.getElementById("podkop-check-input").value.trim();
  if (!dom) return;
  try {
    const d = await api("/api/podkop/check", { method: "POST", body: JSON.stringify({ domain: dom }) });
    const cls = d.route === "vpn" ? "badge-violet" : (d.route === "direct" ? "badge-green" : "badge-red");
    document.getElementById("podkop-check-result").innerHTML =
      `<span class="badge ${cls}">${esc(d.label)}</span> <span class="mono" style="margin-left:8px">${esc(d.ips.join(", ") || "нет IP")}</span>`;
  } catch (e) { toast(e.message, true); }
}

async function addPodkopDomain() {
  const inp = document.getElementById("podkop-add-input");
  const dom = inp.value.trim();
  if (!dom) return;
  try {
    await api("/api/podkop/domains", { method: "POST", body: JSON.stringify({ action: "add", domain: dom }) });
    inp.value = "";
    toast(`Домен ${dom} добавлен в VPN`);
    loadPodkop();
  } catch (e) { toast(e.message, true); }
}

async function removePodkopDomain(dom) {
  if (!confirm(`Удалить ${dom} из VPN-списка?`)) return;
  try {
    await api("/api/podkop/domains", { method: "POST", body: JSON.stringify({ action: "remove", domain: dom }) });
    toast(`Домен ${dom} удалён`);
    loadPodkop();
  } catch (e) { toast(e.message, true); }
}

// ---- ADBLOCK & INTERCEPT-DNS ----
async function loadAdblock() {
  try {
    const d = await api("/api/adblock/status");
    const ab = document.getElementById("adblock-badge");
    if (d.paused_remaining_sec > 0) {
      const mins = Math.ceil(d.paused_remaining_sec / 60);
      ab.className = "badge badge-amber"; ab.textContent = `Пауза (осталось ~${mins} мин)`;
    } else if (d.adblock_active) {
      ab.className = "badge badge-green"; ab.textContent = "Активен";
    } else {
      ab.className = "badge badge-red"; ab.textContent = "Остановлен";
    }
    document.getElementById("adblock-count").textContent = d.blocked_count.toLocaleString("ru-RU");
    document.getElementById("adblock-status-line").textContent = d.status_line || "Заблокированных доменов";

    interceptState = d.intercept_enabled;
    const ib = document.getElementById("intercept-badge");
    ib.className = "badge " + (d.intercept_enabled ? "badge-green" : "badge-muted");
    ib.textContent = d.intercept_enabled ? "Включён" : "Выключен";
    document.getElementById("intercept-total").textContent = d.intercept_total_packets + " пакетов";
    document.getElementById("intercept-detail").textContent = `TCP: ${d.intercept_tcp_packets} (${d.intercept_tcp_bytes} Б) · UDP: ${d.intercept_udp_packets} (${d.intercept_udp_bytes} Б)`;
    document.getElementById("intercept-toggle-btn").textContent = d.intercept_enabled ? "Выключить заворот DNS" : "Включить заворот DNS";

    document.getElementById("adblock-allowed").innerHTML = d.allowed_domains.map(dom =>
      `<span class="chip">${esc(dom)} <button data-action="remove-adblock-domain" data-list-type="allowed" data-domain="${esc(dom)}">×</button></span>`
    ).join("") || '<span class="card-sub">Пусто</span>';
    document.getElementById("adblock-blocked").innerHTML = d.blocked_domains.map(dom =>
      `<span class="chip">${esc(dom)} <button data-action="remove-adblock-domain" data-list-type="blocked" data-domain="${esc(dom)}">×</button></span>`
    ).join("") || '<span class="card-sub">Пусто</span>';
  } catch (e) { toast(e.message, true); }
}

async function pauseAdblock() {
  try { await api("/api/adblock/pause", { method: "POST", body: JSON.stringify({ minutes: 15 }) }); toast("adblock-fast на паузе на 15 минут"); loadAdblock(); }
  catch (e) { toast(e.message, true); }
}
async function resumeAdblock() {
  try { await api("/api/adblock/resume", { method: "POST" }); toast("adblock-fast включён"); loadAdblock(); }
  catch (e) { toast(e.message, true); }
}
async function toggleInterceptDns() {
  try { await api("/api/adblock/intercept", { method: "POST", body: JSON.stringify({ enabled: !interceptState }) }); toast("Intercept-DNS обновлён"); loadAdblock(); }
  catch (e) { toast(e.message, true); }
}
async function editAdblockList(listType, action, domArg) {
  const inp = document.getElementById(listType === "allowed" ? "adblock-allow-input" : "adblock-block-input");
  const domain = domArg || inp.value.trim();
  if (!domain) return;
  try {
    await api("/api/adblock/list", { method: "POST", body: JSON.stringify({ list_type: listType, action, domain }) });
    if (!domArg) inp.value = "";
    toast("Список adblock-fast обновлён");
    loadAdblock();
  } catch (e) { toast(e.message, true); }
}

// ---- CONTROLS ----
async function loadControls() {
  try {
    const d = await api("/api/actions/status");
    const setB = (id, on, textOn = "Онлайн", textOff = "Офлайн") => {
      const el = document.getElementById(id);
      el.className = "badge " + (on ? "badge-green" : "badge-muted");
      el.textContent = on ? textOn : textOff;
    };
    setB("ctrl-pc-badge", d.pc.online, `Онлайн (${d.pc.ping_ms} мс)`, "Выключен / спит");
    setB("ctrl-jarvis-badge", d.jarvis.online, `Онлайн (${d.jarvis.ip})`, "Недоступна");
    document.getElementById("ctrl-jarvis-sub").textContent = d.jarvis.online ? `IP: ${d.jarvis.ip} · ADB: ${d.jarvis.adb_ready ? "готов" : "закрыт"}` : "Колонка не отвечает";
    setB("ctrl-printer-badge", d.printer.online, "Готов", "Выключен");
    document.getElementById("ctrl-printer-meta").textContent = `Порт 9100: ${d.printer.port_9100 ? "да" : "нет"} · Веб-панель: ${d.printer.ews_80 ? "да" : "нет"} · В очереди Windows: ${d.printer.queue_count}`;
    const pLink = document.getElementById("ctrl-printer-link");
    if (pLink && d.printer.url) pLink.href = d.printer.url;
    const pSub = document.getElementById("ctrl-printer-sub");
    if (pSub && d.printer.ip) pSub.textContent = `${d.printer.domain || "printer.lan"} · ${d.printer.ip}`;
    setB("ctrl-lgtv-badge", d.lgtv.online, `Включён (${d.lgtv.ping_ms} мс)`, "Выключен");
    const pcSub = document.getElementById("ctrl-pc-sub"); if (pcSub && d.pc) pcSub.textContent = (d.pc.ip || "—") + " · " + (d.pc.mac || "—");
    document.getElementById("ctrl-lgtv-meta").textContent = d.lgtv.online ? ("Отвечает на ping (" + (d.lgtv.ip || "lg.lan") + ")") : "Не отвечает на ping";
  } catch (e) {}
}

async function sendWol(mac = "") {
  try { const payload = mac ? { mac } : {}; const d = await api("/api/actions/wol", { method: "POST", body: JSON.stringify(payload) }); toast(d.message); }
  catch (e) { toast(e.message, true); }
}
function sendCustomWol() {
  const mac = document.getElementById("wol-custom-mac").value.trim();
  if (mac) sendWol(mac);
}
async function rebootJarvis() {
  if (!confirm("Перезагрузить колонку Джарвис по ADB?")) return;
  try { await api("/api/actions/jarvis/reboot", { method: "POST" }); toast("Команда перезагрузки отправлена на Джарвис"); }
  catch (e) { toast(e.message, true); }
}

// ---- PING & SPEEDTEST ----
async function pollPing(signal = undefined) {
  try {
    const d = await api("/api/net/ping", signal ? { signal } : {});
    const r = d.results;
    document.getElementById("ping-now").textContent =
      `Роутер: ${r.router.ms ?? "—"} мс · Провайдер: ${r.isp.ms ?? "—"} мс · ya.ru: ${r.ya.ms ?? "—"} мс · 1.1.1.1: ${r.cf.ms ?? "—"} мс`;
    pingLabels.push(d.timestamp);
    pingRouter.push(r.router.ms);
    pingIsp.push(r.isp.ms);
    pingYa.push(r.ya.ms);
    pingCf.push(r.cf.ms);
    if (pingLabels.length > 24) { pingLabels.shift(); pingRouter.shift(); pingIsp.shift(); pingYa.shift(); pingCf.shift(); }
    if (pingChart) pingChart.update();
  } catch (e) {
    if (signal) throw e;
    if (e?.name !== "AbortError") toast("Ошибка замера пинга: " + (e?.message || e), true);
  }
}

function renderSpeedtest(history) {
  const last = history[history.length - 1];
  document.getElementById("speedtest-latest").innerHTML = last ? `
    <div class="card"><div class="kpi-label">Загрузка</div><div class="kpi-value">${last.download_mbps} Мбит/с</div></div>
    <div class="card"><div class="kpi-label">Отдача</div><div class="kpi-value">${last.upload_mbps} Мбит/с</div></div>
    <div class="card"><div class="kpi-label">Пинг (1.1.1.1)</div><div class="kpi-value">${last.ping_ms ?? "—"} мс</div><div class="kpi-meta">${esc(last.timestamp)}</div></div>
  ` : '<div class="card-sub">Замеров ещё не было. Нажмите «Запустить Speedtest».</div>';

  if (speedChart) {
    const slice = history.slice(-12);
    speedChart.data.labels = slice.map(x => x.timestamp);
    speedChart.data.datasets[0].data = slice.map(x => x.download_mbps);
    speedChart.data.datasets[1].data = slice.map(x => x.upload_mbps);
    speedChart.update();
  }
}

async function loadSpeedtestHistory() {
  try { const d = await api("/api/net/speedtest/history"); renderSpeedtest(d.history || []); } catch (e) {}
}

async function runSpeedtest() {
  const btn = document.getElementById("btn-speedtest");
  btn.disabled = true; btn.textContent = "⏳ Идёт замер (~10 сек)...";
  try {
    const d = await api("/api/net/speedtest", { method: "POST" });
    renderSpeedtest(d.history || []);
    toast(`Готово: ↓ ${d.result.download_mbps} / ↑ ${d.result.upload_mbps} Мбит/с`);
  } catch (e) { toast(e.message, true); }
  finally { btn.disabled = false; btn.textContent = "🚀 Запустить Speedtest"; }
}

// ---- BACKUPS ----
const BACKUP_STATUS_META = {
  verified: ["badge-green", "Проверен"],
  legacy: ["badge-amber", "Старый формат"],
  incomplete: ["badge-muted", "Не завершён"],
  corrupt: ["badge-red", "Повреждён"],
  unverified: ["badge-muted", "Без проверки"],
};

async function verifyBackupPassport(filename) {
  const box = document.getElementById("backup-passport-box");
  if (!filename) return;
  try {
    const d = await api(`/api/backups/verify/${encodeURIComponent(filename)}`);
    const p = d.passport || {};
    const [cls, lbl] = BACKUP_STATUS_META[d.status] || ["badge-muted", d.status || "—"];
    if (box) {
      box.style.display = "block";
      box.innerHTML = `<div class="card" style="padding:12px"><div><b>Паспорт архива:</b> <span class="mono">${esc(d.name || filename)}</span> <span class="badge ${cls}">${esc(lbl)}</span></div><div class="card-sub" style="margin-top:6px">Формат: v${esc(String(p.format_version || d.format_version || 1))} · Файлов: ${esc(String(p.file_count ?? d.file_count ?? "—"))} · Размер: ${esc(String(d.size_kb ?? "—"))} КБ · SHA-256: <span class="mono">${esc(p.sha256 || d.sha256 || "—")}</span></div><div class="card-sub" style="margin-top:4px">${esc(p.verification_note || "")}</div></div>`;
    }
  } catch (e) {
    toast("Ошибка проверки паспорта: " + e.message, true);
  }
}

async function loadBackups() {
  try {
    const d = await api("/api/backups");
    document.getElementById("backup-next-run").textContent = `Следующий автобэкап: ${d.next_run}`;
    document.getElementById("backups-tbody").innerHTML = d.backups.map(b => {
      const [sCls, sLabel] = BACKUP_STATUS_META[b.status] || ["badge-muted", b.status || "—"];
      const canDl = b.downloadable !== false;
      const dlBtn = canDl
        ? `<a class="btn btn-ghost btn-sm" href="/api/backups/download/${encodeURIComponent(b.name)}">⬇ Скачать</a>`
        : `<span class="badge badge-muted">Скачивание недоступно</span>`;
      const passBtn = `<button class="btn btn-ghost btn-sm" data-action="verify-backup" data-file="${esc(b.name)}">📋 Паспорт</button>`;
      return `<tr>
        <td class="mono">${esc(b.name)} <span class="badge ${sCls}">${esc(sLabel)}</span>${b.sha256 ? ` <span class="badge ${b.sha256_ok ? 'badge-green' : 'badge-red'}" title="SHA-256: ${esc(b.sha256)}">${b.sha256_ok ? '✓ SHA256' : '⚠ SHA256'}</span>` : ""}</td>
        <td>${esc(b.mtime)}</td>
        <td>${b.size_kb} КБ</td>
        <td><div class="row" style="gap:6px">${passBtn}${dlBtn}</div></td>
      </tr>`;
    }).join("") || '<tr><td colspan="4" class="card-sub">Архивов пока нет</td></tr>';
  } catch (e) { toast(e.message, true); }
}

async function runBackupNow() {
  const btn = document.getElementById("btn-backup-now");
  btn.disabled = true; btn.textContent = "⏳ Создаю бэкап...";
  try {
    await api("/api/backups/run", { method: "POST" });
    toast("Свежий бэкап роутера создан");
    loadBackups();
  } catch (e) { toast(e.message, true); }
  finally { btn.disabled = false; btn.textContent = "💾 Сделать бэкап сейчас"; }
}

// ---- DIAGNOSTICS & LOGS ----
async function runDiagPing() {
  const target = document.getElementById("diag-ping-input").value.trim();
  const out = document.getElementById("diag-ping-out");
  out.textContent = "Выполняю ping...";
  try { const d = await api("/api/diag/ping", { method: "POST", body: JSON.stringify({ target }) }); out.textContent = d.output; }
  catch (e) { out.textContent = e.message; }
}

async function runDiagNslookup() {
  const domain = document.getElementById("diag-ns-domain").value.trim();
  const dns = document.getElementById("diag-ns-dns").value;
  const out = document.getElementById("diag-ns-out");
  out.textContent = "Запрос DNS...";
  try { const d = await api("/api/diag/nslookup", { method: "POST", body: JSON.stringify({ domain, dns }) }); out.textContent = d.output; }
  catch (e) { out.textContent = e.message; }
}

async function loadLogs(flt = "all") {
  const el = document.getElementById("router-logs");
  el.textContent = "Загрузка логов...";
  try { const d = await api("/api/logs?filter=" + encodeURIComponent(flt)); el.textContent = d.lines.join("\n") || "Нет записей по этому фильтру"; }
  catch (e) { el.textContent = e.message; }
}

async function reloadWifi() {
  if (!confirm("Перезапустить Wi-Fi на роутере AX3000T? Беспроводные устройства переподключатся через ~5 секунд.")) return;
  try { await api("/api/router/wifi-reload", { method: "POST", body: JSON.stringify({ confirm: true }) }); toast("Wi-Fi перезагружается"); }
  catch (e) { toast(e.message, true); }
}

async function rebootRouter() {
  if (!confirm("Перезагрузить роутер AX3000T? Интернет пропадёт примерно на 1 минуту.")) return;
  try { await api("/api/router/reboot", { method: "POST", body: JSON.stringify({ confirm: true }) }); toast("Роутер отправлен на перезагрузку"); }
  catch (e) { toast(e.message, true); }
}

// ---- PASSWORD MODAL ----
function openPasswordModal() {
  document.getElementById("pw-current").value = "";
  document.getElementById("pw-new").value = "";
  document.getElementById("pw-confirm").value = "";
  document.getElementById("modal-password").classList.add("open");
}
function closeModal(id) { document.getElementById(id).classList.remove("open"); }

async function submitPasswordChange() {
  const cur = document.getElementById("pw-current").value;
  const nw = document.getElementById("pw-new").value;
  const cf = document.getElementById("pw-confirm").value;
  if (nw !== cf) { toast("Пароли не совпадают", true); return; }
  try {
    const d = await api("/api/auth/change-password", { method: "POST", body: JSON.stringify({ current_password: cur, new_password: nw }) });
    if (d.csrf_token) CSRF_TOKEN = d.csrf_token;
    closeModal("modal-password");
    toast(d.message || "Пароль обновлён");
  } catch (e) { toast(e.message, true); }
}

// ---- INIT ----
window.addEventListener("DOMContentLoaded", () => {
  document.querySelectorAll(".nav-btn").forEach(btn => {
    btn.addEventListener("click", () => switchTab(btn.dataset.tab));
  });
  initCharts();
  refreshCurrentTab();
  pollManager.start();
});

// ---- UPGRADES V2: TOPOLOGY, HISTORY, TV REMOTE, TELEGRAM ----
let topoNetwork = null;
let topoNodes = null;
let topoEdges = null;
let topoHierarchical = true;

function _topoOptions() {
  return {
    layout: topoHierarchical
      ? { hierarchical: { enabled: true, direction: "UD", sortMethod: "directed", levelSeparation: 110, nodeSpacing: 150, treeSpacing: 170 } }
      : { hierarchical: { enabled: false } },
    physics: topoHierarchical
      ? { enabled: false }
      : { enabled: true, stabilization: { iterations: 120 }, barnesHut: { gravitationalConstant: -4500, springLength: 130 } },
    interaction: { hover: true, tooltipDelay: 120, navigationButtons: false, zoomView: true },
  };
}

function fitTopology() {
  if (topoNetwork) topoNetwork.fit({ animation: { duration: 250, easingFunction: "easeInOutQuad" } });
}

function toggleTopologyLayout() {
  topoHierarchical = !topoHierarchical;
  const btn = document.getElementById("btn-topo-layout");
  if (btn) btn.textContent = topoHierarchical ? "Режим: Иерархия" : "Режим: Граф (Force)";
  if (topoNetwork) {
    topoNetwork.setOptions(_topoOptions());
    setTimeout(() => fitTopology(), 80);
  } else {
    loadTopology();
  }
}

async function loadTopology(signal = undefined) {
  const box = document.getElementById("topology-canvas");
  const detail = document.getElementById("topology-detail");
  if (!box) return;
  if (typeof vis === "undefined" || !vis.Network) {
    box.innerHTML = '<div style="padding:24px;color:#fbbf24">Библиотека vis-network не загрузилась. Обновите страницу (Ctrl+F5).</div>';
    return;
  }
  try {
    const d = await api("/api/topology", signal ? { signal } : {});
    const nodeColors = {
      internet: { background: "#0284c7", border: "#38bdf8", font: { color: "#f8fafc" } },
      router:   { background: "#4f46e5", border: "#818cf8", font: { color: "#f8fafc" } },
      band:     { background: "#1e293b", border: "#64748b", font: { color: "#e2e8f0" } },
      online:   { background: "#065f46", border: "#34d399", font: { color: "#ecfdf5" } },
      offline:  { background: "#1f2937", border: "#475569", font: { color: "#94a3b8" } },
      unknown:  { background: "#78350f", border: "#fbbf24", font: { color: "#fef3c7" } },
    };
    const nextNodes = (d.nodes || []).map(n => {
      const item = {
        id: n.id,
        label: n.label,
        level: n.level,
        title: n.title,
        meta: n.meta || null,
        room: n.room || "",
        shape: "box",
        margin: 8,
        borderWidth: 2,
        color: nodeColors[n.group] || nodeColors.online,
        font: { color: (nodeColors[n.group] || nodeColors.online).font.color, size: 12, face: "Inter, system-ui, sans-serif" },
      };
      if (!topoHierarchical && n.pinned && typeof n.x === "number" && typeof n.y === "number") {
        item.x = n.x;
        item.y = n.y;
      }
      return item;
    });
    const nextEdges = (d.edges || []).map((e, idx) => ({
      id: e.id || `e_${e.from}_${e.to}_${idx}`,
      from: e.from,
      to: e.to,
      dashes: !!e.dashes,
      color: { color: e.dashes ? "#475569" : "#38bdf8", opacity: e.dashes ? 0.45 : 0.75 },
      width: e.dashes ? 1 : 2,
      smooth: { type: "cubicBezier" },
    }));

    if (!topoNetwork || !topoNodes || !topoEdges) {
      topoNodes = new vis.DataSet(nextNodes);
      topoEdges = new vis.DataSet(nextEdges);
      topoNetwork = new vis.Network(box, { nodes: topoNodes, edges: topoEdges }, _topoOptions());
      topoNetwork.on("click", params => {
        if (!detail || !params.nodes.length) return;
        const node = topoNodes.get(params.nodes[0]);
        if (!node) return;
        if (node.meta) {
          const m = node.meta;
          const sig = m.signal != null ? ` · Сигнал: ${m.signal} dBm` : "";
          const room = m.room ? ` · Комната: <b>${esc(m.room)}</b>` : "";
          detail.innerHTML =
            `<b>${esc(m.name)}</b> (${esc(m.lan_domain || "без .lan")}) · IP: <code>${esc(m.ip || "—")}</code> · MAC: <code>${esc(m.mac)}</code>` +
            `${room} · Производитель: <b>${esc(m.vendor || "—")}</b> · Канал: ${esc(m.band)}${sig}`;
        } else {
          detail.textContent = (node.title || node.label || "").replace(/\n/g, " — ");
        }
      });
      topoNetwork.on("dragEnd", params => {
        if (topoHierarchical || !params.nodes || !params.nodes.length) return;
        const nid = params.nodes[0];
        const node = topoNodes.get(nid);
        if (!node || !node.meta || !node.meta.mac) return;
        const pos = topoNetwork.getPositions([nid])[nid];
        if (!pos) return;
        api("/api/devices/meta", {
          method: "POST",
          body: JSON.stringify({ mac: node.meta.mac, pos_x: Math.round(pos.x), pos_y: Math.round(pos.y), pinned: true }),
        }).catch(() => {});
      });
      setTimeout(() => { if (topoNetwork) topoNetwork.fit({ animation: false }); }, 80);
    } else {
      // Non-destructive in-place diff update: preserves zoom, pan, and selected node
      const nextNodeIds = new Set(nextNodes.map(n => n.id));
      const staleNodeIds = topoNodes.getIds().filter(id => !nextNodeIds.has(id));
      if (staleNodeIds.length) topoNodes.remove(staleNodeIds);
      topoNodes.update(nextNodes);

      const nextEdgeIds = new Set(nextEdges.map(e => e.id));
      const staleEdgeIds = topoEdges.getIds().filter(id => !nextEdgeIds.has(id));
      if (staleEdgeIds.length) topoEdges.remove(staleEdgeIds);
      topoEdges.update(nextEdges);
    }
  } catch (e) {
    if (e && e.name === "AbortError") return;
    if (signal) throw e;
    toast("Ошибка загрузки карты сети: " + e.message, true);
  }
}

// ---- DEVICE PRESENCE HISTORY ----
async function loadDeviceHistory() {
  const tb = document.getElementById("history-events-tbody");
  if (!tb) return;
  try {
    const d = await api("/api/devices/history");
    const evs = d.events || [];
    if (!evs.length) {
      tb.innerHTML = '<tr><td colspan="5" class="card-sub">Событий появлений/отключений пока нет (сбор идёт раз в минуту)</td></tr>';
      return;
    }
    tb.innerHTML = evs.map(ev => {
      const isNew = ev.event === "new_device" || ev.event === "new";
      const isUp = ev.event === "online" || isNew;
      const label = isNew ? "Новое" : (ev.event === "online" ? "Подключилось" : "Отключилось");
      const cls = isNew ? "badge-amber" : (isUp ? "badge-emerald" : "badge-muted");
      return `<tr>
        <td>${esc(ev.ts || ev.time || "")}</td>
        <td><span class="badge ${cls}">${label}</span></td>
        <td>${esc(ev.name || "—")}</td>
        <td><code>${esc(ev.ip || "—")}</code></td>
        <td><code>${esc(ev.mac || "—")}</code></td>
      </tr>`;
    }).join("");
  } catch (e) {
    tb.innerHTML = `<tr><td colspan="5" class="card-sub">Ошибка: ${esc(e.message)}</td></tr>`;
  }
}

// ---- TV REMOTE (LG webOS + SAMSUNG) ----
const TV_STATE_META = {
  ready: { cls: "badge-emerald", label: "Готов" },
  connecting: { cls: "badge-amber", label: "Подключение…" },
  awaiting_confirmation: { cls: "badge-amber", label: "Подтвердите на ТВ" },
  pairing_required: { cls: "badge-amber", label: "Нужно сопряжение" },
  no_response: { cls: "badge-rose", label: "Нет ответа" },
  off: { cls: "badge-muted", label: "Выключен" },
};

async function loadTvStatus() {
  try {
    const lg = await api("/api/tv/lg/status");
    const lgBadge = document.getElementById("lg-badge");
    const lgMsg = document.getElementById("lg-status-msg");
    const st = TV_STATE_META[lg.state] || (lg.online ? TV_STATE_META.ready : TV_STATE_META.off);
    if (lgBadge) {
      lgBadge.className = "badge " + st.cls;
      lgBadge.textContent = lg.state === "ready" && lg.paired ? "Онлайн · Сопряжён" : st.label;
    }
    if (lgMsg) lgMsg.textContent = lg.message || st.label;
  } catch (e) {}

  try {
    const sam = await api("/api/tv/samsung/status");
    const sBadge = document.getElementById("samsung-badge");
    const sMsg = document.getElementById("samsung-status-msg");
    const st = TV_STATE_META[sam.state] || (sam.online ? TV_STATE_META.ready : TV_STATE_META.off);
    if (sBadge) {
      sBadge.className = "badge " + st.cls;
      sBadge.textContent = sam.state === "ready" ? "Онлайн · Готов" : st.label;
    }
    if (sMsg) sMsg.textContent = sam.message || st.label;
  } catch (e) {}
}

async function lgAction(url, body = null) {
  try {
    const opts = { method: "POST" };
    if (body) opts.body = JSON.stringify(body);
    const d = await api(url, opts);
    toast(d.message || "Команда отправлена на LG TV");
    loadTvStatus();
  } catch (e) {
    toast(e.message, true);
  }
}

async function sendLgToast() {
  const inp = document.getElementById("lg-toast-input");
  const msg = (inp?.value || "").trim();
  if (!msg) { toast("Введите текст сообщения", true); return; }
  await lgAction("/api/tv/lg/toast", { message: msg });
  if (inp) inp.value = "";
}

async function loadLgInputs() {
  const box = document.getElementById("lg-inputs-list");
  if (!box) return;
  try {
    const d = await api("/api/tv/lg/inputs");
    const list = d.inputs || [];
    box.innerHTML = list.length
      ? list.map(i => `<button class="btn btn-ghost btn-sm" data-action="lg-input" data-input-id="${esc(i.id)}">${esc(i.label || i.id)}</button>`).join("")
      : '<span class="card-sub">Входы не найдены</span>';
  } catch (e) { toast(e.message, true); }
}

async function loadLgApps() {
  const box = document.getElementById("lg-apps-list");
  if (!box) return;
  try {
    const d = await api("/api/tv/lg/apps");
    const list = d.apps || [];
    box.innerHTML = list.length
      ? list.map(a => `<button class="btn btn-ghost btn-sm" data-action="lg-app" data-app-id="${esc(a.id)}">${esc(a.title || a.id)}</button>`).join("")
      : '<span class="card-sub">Приложения не найдены</span>';
  } catch (e) { toast(e.message, true); }
}

async function samsungKey(key) {
  try {
    const d = await api("/api/tv/samsung/key", { method: "POST", body: JSON.stringify({ key }) });
    toast(d.message || ("Отправлена кнопка " + key));
  } catch (e) {
    toast(e.message, true);
  }
}

// ---- TELEGRAM NOTIFICATIONS ----
async function loadTelegram() {
  try {
    const cfg = await api("/api/notifications/config");
    const setChk = (id, v) => { const el = document.getElementById(id); if (el) el.checked = !!v; };
    setChk("tg-enabled", cfg.enabled);
    setChk("tg-alert-unknown", cfg.alert_unknown_device);
    setChk("tg-alert-wan", cfg.alert_wan_down);
    setChk("tg-alert-podkop", cfg.alert_podkop_down);
    const chatEl = document.getElementById("tg-chat-id");
    if (chatEl) chatEl.value = cfg.chat_id || "";
    const tokEl = document.getElementById("tg-token");
    if (tokEl) tokEl.value = "";
    const hint = document.getElementById("tg-token-hint");
    if (hint) hint.textContent = cfg.has_token ? ("Токен сохранён: " + cfg.token_masked) : "Токен ещё не задан";
    const badge = document.getElementById("tg-status-badge");
    if (badge) {
      badge.className = "badge " + (cfg.enabled && cfg.has_token && cfg.chat_id ? "badge-emerald" : "badge-muted");
      badge.textContent = cfg.enabled && cfg.has_token && cfg.chat_id ? "Активно" : "Выключено";
    }
  } catch (e) { toast(e.message, true); }
  loadTelegramLog();
}

async function saveTelegramConfig() {
  const payload = {
    enabled: !!document.getElementById("tg-enabled")?.checked,
    chat_id: (document.getElementById("tg-chat-id")?.value || "").trim(),
    alert_unknown_device: !!document.getElementById("tg-alert-unknown")?.checked,
    alert_wan_down: !!document.getElementById("tg-alert-wan")?.checked,
    alert_podkop_down: !!document.getElementById("tg-alert-podkop")?.checked,
  };
  const tok = (document.getElementById("tg-token")?.value || "").trim();
  if (tok) payload.bot_token = tok;
  try {
    await api("/api/notifications/config", { method: "POST", body: JSON.stringify(payload) });
    toast("Настройки Telegram сохранены");
    loadTelegram();
  } catch (e) { toast(e.message, true); }
}

async function testTelegram() {
  try {
    const d = await api("/api/notifications/test", { method: "POST" });
    toast(d.message || "Тестовое сообщение отправлено");
    loadTelegramLog();
  } catch (e) { toast(e.message, true); }
}

async function loadTelegramLog() {
  const tb = document.getElementById("tg-log-tbody");
  if (!tb) return;
  try {
    const d = await api("/api/notifications/log");
    const rows = d.log || [];
    if (!rows.length) {
      tb.innerHTML = '<tr><td colspan="3" class="card-sub">Уведомлений пока не отправлялось</td></tr>';
      return;
    }
    tb.innerHTML = rows.map(r => `<tr>
      <td>${esc(r.ts || r.time || "")}</td>
      <td><span class="badge ${r.ok ? "badge-emerald" : "badge-danger"}">${r.ok ? "OK" : "Ошибка"}</span></td>
      <td>${esc(r.message || r.text || "")}</td>
    </tr>`).join("");
  } catch (e) {}
}


// ---- AUTH LOGOUT (POST + CSRF) ----
async function logout() {
  try {
    await api("/logout", { method: "POST" });
  } catch (e) {}
  location.href = "/login";
}

async function logoutAll() {
  if (!confirm("Завершить все активные сессии на всех устройствах?")) return;
  try {
    await api("/api/auth/logout-all", { method: "POST" });
  } catch (e) {}
  location.href = "/login";
}

// ---- DEVICE META MODAL (KNOWN / NOTE / ICON) ----
function openDeviceMetaModal(mac, known, note, icon) {
  document.getElementById("meta-mac").value = mac || "";
  document.getElementById("meta-known").checked = !!known;
  document.getElementById("meta-note").value = note || "";
  document.getElementById("meta-icon").value = icon || "";
  document.getElementById("modal-device-meta").classList.add("open");
}

async function submitDeviceMeta() {
  try {
    await api("/api/devices/meta", {
      method: "POST",
      body: JSON.stringify({
        mac: document.getElementById("meta-mac").value.trim(),
        known: document.getElementById("meta-known").checked,
        note: document.getElementById("meta-note").value.trim(),
        icon: document.getElementById("meta-icon").value,
      }),
    });
    closeModal("modal-device-meta");
    toast("Метка устройства сохранена");
    loadDevices();
  } catch (e) { toast(e.message, true); }
}

// ---- SAMSUNG H-SERIES CONFIG ----
async function saveSamsungConfig() {
  const token = (document.getElementById("sam-token")?.value || "").trim();
  const sid = (document.getElementById("sam-session-id")?.value || "").trim();
  try {
    const d = await api("/api/tv/samsung/config", {
      method: "POST",
      body: JSON.stringify({ samsung_token: token, samsung_session_id: sid }),
    });
    toast(d.message || "Настройки Samsung сохранены");
    loadTvStatus();
  } catch (e) { toast(e.message, true); }
}

// ---- DELEGATED CLICK HANDLER (NO INLINE DYNAMIC ONCLICK / ZERO DOM-XSS) ----
document.addEventListener("click", (ev) => {
  const el = ev.target.closest("[data-action]");
  if (!el) return;
  const act = el.dataset.action;
  if (act === "copy-text") {
    const txt = el.dataset.copy || "";
    navigator.clipboard?.writeText(txt);
    toast("Путь скопирован: " + txt);
  } else if (act === "pin-device") {
    openPinModal(el.dataset.mac || "", el.dataset.ip || "", el.dataset.name || "");
  } else if (act === "edit-meta") {
    openDeviceMetaModal(el.dataset.mac || "", el.dataset.known === "1", el.dataset.note || "", el.dataset.icon || "");
  } else if (act === "delete-static") {
    deleteStaticHost(el.dataset.section || "");
  } else if (act === "remove-podkop-domain") {
    removePodkopDomain(el.dataset.domain || "");
  } else if (act === "remove-adblock-domain") {
    editAdblockList(el.dataset.listType || "allowed", "remove", el.dataset.domain || "");
  } else if (act === "lg-input") {
    lgAction("/api/tv/lg/input", { input_id: el.dataset.inputId || "" });
  } else if (act === "lg-app") {
    lgAction("/api/tv/lg/launch", { app_id: el.dataset.appId || "" });
  } else if (act === "call") {
    const fnMap = {
      addPodkopDomain, checkPodkopDomain, fitTopology, loadControls, loadDeviceHistory, loadDevices,
      loadLgApps, loadLgInputs, loadScenarios, loadServices, loadStaticDhcp, loadTelegramLog, loadTopology,
      logout, logoutAll, openPasswordModal, openPinModal, pauseAdblock, pollPing,
      rebootJarvis, rebootRouter, refreshCurrentTab, reloadWifi, resumeAdblock,
      runBackupNow, runDiagNslookup, runDiagPing, runSpeedtest, saveSamsungConfig,
      saveTelegramConfig, sendCustomWol, sendLgToast, submitDeviceMeta,
      submitPasswordChange, submitPinDevice, testTelegram, toggleInterceptDns, toggleTopologyLayout,
    };
    const fn = fnMap[el.dataset.fn || ""];
    if (typeof fn === "function") fn();
  } else if (act === "close-modal") {
    closeModal(el.dataset.modal || "");
  } else if (act === "adblock-edit") {
    editAdblockList(el.dataset.listType || "allowed", el.dataset.op || "add");
  } else if (act === "load-logs") {
    loadLogs(el.dataset.filter || "all");
  } else if (act === "run-scenario") {
    runScenarioById(Number(el.dataset.scenarioId || 0));
  } else if (act === "verify-backup") {
    verifyBackupPassport(el.dataset.file || "");
  } else if (act === "samsung-key") {
    samsungKey(el.dataset.key || "");
  } else if (act === "wol-pc") {
    sendWol();
  } else if (act === "lg-action") {
    lgAction(el.dataset.url || "");
  } else if (act === "lg-volume") {
    const payload = { action: el.dataset.volAction || "" };
    if (el.dataset.mute === "true") payload.mute = true;
    else if (el.dataset.mute === "false") payload.mute = false;
    lgAction(el.dataset.url || "/api/tv/lg/volume", payload);
  }
});

// ---- P2.4: Pointer Events one-handed repeat guard for TV volume/channel buttons ----
(function initTvPointerRepeat() {
  let holdTimer = null;
  let repeatTimer = null;
  function stopRepeat() {
    clearTimeout(holdTimer);
    clearInterval(repeatTimer);
    holdTimer = null;
    repeatTimer = null;
  }
  document.addEventListener("pointerdown", e => {
    const el = e.target.closest("[data-repeat='true']");
    if (!el) return;
    stopRepeat();
    holdTimer = setTimeout(() => {
      repeatTimer = setInterval(() => {
        const act = el.dataset.action;
        if (act === "samsung-key") samsungKey(el.dataset.key || "");
        else if (act === "lg-volume") lgAction(el.dataset.url || "/api/tv/lg/volume", { action: el.dataset.volAction || "" });
      }, 380);
    }, 450);
  });
  ["pointerup", "pointercancel", "pointerleave"].forEach(ev => document.addEventListener(ev, stopRepeat));
  window.addEventListener("blur", stopRepeat);
})();

// ---- P3.1: LOCAL HOME SCENARIOS ----
async function loadScenarios() {
  if (window.ScenariosUI) return window.ScenariosUI.load();
  const box = document.getElementById("scenarios-list");
  if (!box) return;
  try {
    const d = await api("/api/scenarios");
    const list = d.scenarios || [];
    if (!list.length) {
      box.innerHTML = '<span class="card-sub">Сценариев пока нет</span>';
      return;
    }
    box.innerHTML = list.map(sc =>
      `<button class="btn btn-ghost btn-sm" data-action="run-scenario" data-scenario-id="${sc.id}" title="${esc(sc.description || sc.name)}">${esc(sc.icon || "⚡")} ${esc(sc.name)}</button>`
    ).join("");
  } catch (e) {
    box.innerHTML = '<span class="card-sub">Не удалось загрузить сценарии</span>';
  }
}

async function runScenarioById(id) {
  if (!id) return;
  const st = document.getElementById("scenarios-status");
  if (st) st.textContent = "Выполнение сценария…";
  try {
    const d = await api(`/api/scenarios/${id}/run`, { method: "POST", body: JSON.stringify({}) });
    const run = d.run || {};
    const ok = run.status === "ok";
    const summary = ok
      ? `Сценарий «${run.scenario_name || id}» выполнен`
      : `Сценарий «${run.scenario_name || id}»: ${run.error || run.status}`;
    if (st) st.textContent = summary;
    toast(summary, !ok);
  } catch (e) {
    if (st) st.textContent = "Ошибка запуска: " + e.message;
    toast(e.message, true);
  }
}
