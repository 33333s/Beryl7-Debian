/* GL-MT3600BE Console Frontend (adapted from er2-debian WebUI, MIT) */
const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => Array.from(document.querySelectorAll(sel));

const TAB_TITLES = {
  dashboard: "总览",
  accel: "硬件加速",
  cpu: "CPU / 风扇",
  wifi: "无线",
  ports: "端口",
  storage: "存储",
  network: "网络",
  services: "VPN / 服务",
  firewall: "防火墙",
  shell: "终端",
  system: "系统",
};

let activeTab = "dashboard";
let pollTimer = null;
let fwState = null;
let ctCache = [];
let shellLoaded = false;

function icon(name, cls = "") {
  return `<svg class="ic ${cls}"><use href="/icons/sprite.svg#ic-${name}"></use></svg>`;
}

function toast(msg, isErr = false) {
  const el = $("#toast");
  el.textContent = msg;
  el.className = "toast" + (isErr ? " err" : "");
  clearTimeout(toast._t);
  toast._t = setTimeout(() => el.classList.add("hidden"), 2800);
}

function fmtBytes(b) {
  if (!b || b < 0) return "0 B";
  const u = ["B", "KB", "MB", "GB", "TB"];
  let i = 0, v = Number(b);
  while (v >= 1024 && i < u.length - 1) { v /= 1024; i++; }
  return `${v.toFixed(i === 0 ? 0 : 1)} ${u[i]}`;
}

function fmtRate(mbps) {
  if (!mbps || mbps < 0.01) return "0.00M";
  if (mbps >= 1000) return `${(mbps / 1000).toFixed(2)}G`;
  return `${mbps.toFixed(2)}M`;
}

function fmtSpeed(mbps) {
  if (!mbps) return "DOWN";
  return mbps >= 1000 ? `${mbps / 1000}G` : `${mbps}M`;
}

function fmtUptime(sec) {
  const d = Math.floor(sec / 86400);
  const h = Math.floor((sec % 86400) / 3600);
  const m = Math.floor((sec % 3600) / 60);
  const s = Math.floor(sec % 60);
  return (d ? `${d}d ` : "") + `${String(h).padStart(2, "0")}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
}

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

function kv(rows) {
  return rows.map(([k, v]) => `<div class="kv-item"><span class="kv-k">${esc(k)}</span><span class="kv-v">${esc(v)}</span></div>`).join("");
}

function tempCls(t) {
  return t >= 85 ? "fill-danger" : (t >= 70 ? "fill-warn" : "fill-ok");
}

function cssVar(name) {
  return getComputedStyle(document.documentElement).getPropertyValue(name).trim();
}

function applyTheme(theme) {
  document.documentElement.setAttribute("data-theme", theme);
  try { localStorage.setItem("mt_theme", theme); } catch (e) { /* private mode */ }
  const isDark = theme === "dark";
  $("#theme-icon").innerHTML = `<use href="/icons/sprite.svg#ic-${isDark ? "sun" : "moon"}"></use>`;
  $("#theme-label").textContent = isDark ? "浅色" : "深色";
  if (activeTab === "dashboard") refreshTelemetry();
}

async function api(url, opts = {}) {
  const res = await fetch(url, {
    credentials: "same-origin",
    headers: { "Content-Type": "application/json" },
    ...opts,
  });
  if (res.status === 401) {
    $("#login-overlay").classList.remove("hidden");
    throw new Error("Unauthorized");
  }
  return await res.json();
}

const post = (url, body) => api(url, { method: "POST", body: JSON.stringify(body) });

/* ==================== CHARTS ==================== */
function drawChart(canvasId, seriesList, yMaxFixed = null) {
  const canvas = $(canvasId);
  if (!canvas) return;
  // clientWidth/Height are layout px (unaffected by CSS zoom); scale the backing
  // store by devicePixelRatio * zoom so lines stay sharp on scaled 4K layouts.
  const zoom = parseFloat(getComputedStyle(document.body).zoom) || 1;
  const dpr = (window.devicePixelRatio || 1) * zoom;
  const W = canvas.clientWidth, H = canvas.clientHeight;
  if (W < 10) return;
  canvas.width = Math.round(W * dpr);
  canvas.height = Math.round(H * dpr);
  const ctx = canvas.getContext("2d");
  ctx.scale(dpr, dpr);
  const padL = 40, padR = 10, padT = 10, padB = 18;
  const cw = W - padL - padR, ch = H - padT - padB;

  ctx.clearRect(0, 0, W, H);
  let yMax = yMaxFixed;
  if (!yMax) {
    let m = 1;
    for (const s of seriesList) for (const v of s.data) if (v > m) m = v;
    yMax = m * 1.15;
  }

  ctx.strokeStyle = cssVar("--chart-grid");
  ctx.fillStyle = cssVar("--muted");
  ctx.font = "11px monospace";
  ctx.lineWidth = 1;
  for (let i = 0; i <= 4; i++) {
    const y = padT + (ch * i) / 4;
    ctx.beginPath(); ctx.moveTo(padL, y); ctx.lineTo(W - padR, y); ctx.stroke();
    const val = yMax * (1 - i / 4);
    ctx.fillText(val >= 100 ? Math.round(val) : val.toFixed(1), 4, y + 4);
  }

  for (const s of seriesList) {
    const arr = s.data;
    if (arr.length < 2) continue;
    ctx.beginPath();
    arr.forEach((v, idx) => {
      const x = padL + (cw * idx) / (arr.length - 1);
      const y = padT + ch - (Math.min(v, yMax) / yMax) * ch;
      if (idx === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
    });
    ctx.strokeStyle = s.color;
    ctx.lineWidth = 2;
    ctx.stroke();
    if (s.fillAlpha) {
      ctx.save();
      ctx.globalAlpha = s.fillAlpha;
      ctx.lineTo(padL + cw, padT + ch);
      ctx.lineTo(padL, padT + ch);
      ctx.closePath();
      ctx.fillStyle = s.color;
      ctx.fill();
      ctx.restore();
    }
  }
}

/* ==================== DASHBOARD ==================== */
async function refreshTelemetry() {
  try {
    const data = await api("/api/telemetry");
    const L = data.latest || {};
    const H = data.history || [];
    if (!L.cpu) return;

    $("#top-uptime").textContent = fmtUptime(L.uptime || 0);
    const cpuTemp = (L.thermals || []).find((t) => t.source === "soc")?.temp_c ?? 0;
    $("#top-temp").textContent = `${cpuTemp}°C`;
    $("#top-fan").textContent = L.fan ? `风扇 ${L.fan.rpm} RPM` : "风扇 --";
    const wan = L.net?.eth0;
    $("#top-wan").textContent = wan ? `WAN ${fmtRate(wan.rx_mbps)} / ${fmtRate(wan.tx_mbps)}` : "WAN --";

    if (activeTab !== "dashboard") return;

    $("#kpi-cpu").textContent = `${L.cpu.total.toFixed(1)}%`;
    $("#bar-cpu").style.width = `${Math.min(100, L.cpu.total)}%`;
    $("#kpi-cpu-sub").textContent = `${L.cpu.freq_mhz} MHz · ${L.cpu.governor} · ${L.cpu.loadavg.join(" ")}`;

    $("#kpi-mem").textContent = `${L.memory.percent}%`;
    $("#bar-mem").style.width = `${Math.min(100, L.memory.percent)}%`;
    $("#kpi-mem-sub").textContent = `${fmtBytes(L.memory.used)} / ${fmtBytes(L.memory.total)}`;

    const ppeBound = Object.values(L.ppe || {}).reduce((a, p) => a + (p.bound || 0), 0);
    $("#kpi-ct").textContent = `${L.conntrack.count}`;
    $("#bar-ct").style.width = `${Math.min(100, L.conntrack.percent)}%`;
    $("#kpi-ct-sub").textContent = `HW ${L.conntrack.hw_offloaded ?? 0} · SW ${L.conntrack.sw_offloaded ?? 0} · PPE ${ppeBound} · /${L.conntrack.max}`;

    $("#kpi-temp").textContent = `${cpuTemp}°C`;
    $("#bar-temp").style.width = `${Math.min(100, (cpuTemp / 110) * 100)}%`;
    const wifiT = (L.thermals || []).filter((t) => t.source === "wifi").map((t) => `${t.name.replace("Wi-Fi ", "")} ${t.temp_c}°`).join(" · ");
    $("#kpi-temp-sub").textContent = wifiT ? `Wi-Fi ${wifiT}` : `${L.thermals.length} 路`;

    $("#dash-cores").innerHTML = (L.cpu.cores || []).map((c) => `
      <div class="bar-row">
        <div class="bar-row-head"><span>CPU${c.id}${c.online ? "" : " OFF"}</span><span>${c.usage.toFixed(1)}% · ${c.freq_mhz}MHz</span></div>
        <div class="meter"><div class="meter-fill fill-primary" style="width:${Math.min(100, c.usage)}%"></div></div>
      </div>`).join("");

    $("#dash-thermals").innerHTML = (L.thermals || []).map((t) => `<div class="bar-row">
        <div class="bar-row-head"><span>${esc(t.name)}</span><span>${t.temp_c}°C</span></div>
        <div class="meter"><div class="meter-fill ${tempCls(t.temp_c)}" style="width:${Math.min(100, (t.temp_c / 110) * 100)}%"></div></div>
      </div>`).join("") + (L.fan ? `<div class="bar-row">
        <div class="bar-row-head"><span>风扇</span><span>${L.fan.rpm} RPM · PWM ${L.fan.pwm}</span></div>
        <div class="meter"><div class="meter-fill fill-primary" style="width:${Math.min(100, (L.fan.pwm / 255) * 100)}%"></div></div>
      </div>` : "");

    const c1 = cssVar("--chart-1"), c2 = cssVar("--chart-2"), c3 = cssVar("--chart-3");
    drawChart("#chart-net", [
      { data: H.map((x) => x.wan_rx_mbps || 0), color: c1, fillAlpha: 0.14 },
      { data: H.map((x) => x.wan_tx_mbps || 0), color: c2, fillAlpha: 0.10 },
      { data: H.map((x) => x.lan_rx_mbps || 0), color: c3 },
    ]);
    drawChart("#chart-cpu", [
      { data: H.map((x) => x.cpu || 0), color: c1, fillAlpha: 0.14 },
      { data: H.map((x) => x.cpu_temp || 0), color: c3 },
      { data: H.map((x) => x.mem || 0), color: c2 },
    ], 100);

    $$(".port-tile[data-port]").forEach((tile) => {
      const nr = L.net?.[tile.dataset.port];
      const rEl = tile.querySelector(".port-rates");
      if (nr && rEl) rEl.textContent = `RX ${fmtRate(nr.rx_mbps)}  TX ${fmtRate(nr.tx_mbps)}`;
    });
  } catch (e) { /* handled */ }
}

async function loadDashboardStatic() {
  const ov = await api("/api/overview");
  const sys = ov.system;
  const L = ov.telemetry.latest || {};
  const portTiles = (ov.ports.ports || []).map((p) => {
    const nr = L.net?.[p.name];
    return `<div class="port-tile ${p.carrier ? "up" : ""}" data-port="${esc(p.name)}">
      <div class="port-top">
        <span class="port-title">${icon("ethernet-port")} ${esc(p.role)} · ${esc(p.name)}</span>
        <span class="port-led ${p.carrier ? "on" : ""}"></span>
      </div>
      <div class="port-speed">${esc(p.carrier ? `${fmtSpeed(p.speed_mbps)} ${p.duplex}` : "DOWN")}${p.ips.length ? " · " + esc(p.ips[0]) : ""}</div>
      <div class="port-rates">${nr ? `RX ${fmtRate(nr.rx_mbps)}  TX ${fmtRate(nr.tx_mbps)}` : "--"}</div>
    </div>`;
  });
  const radios = (ov.wifi.radios || []).map((r) => {
    const aps = (ov.wifi.interfaces || []).filter((i) => i.type === "AP").length;
    return `<div class="port-tile sfp-up">
      <div class="port-top">
        <span class="port-title">${icon("radio")} Wi-Fi ${esc(r.name)}</span>
        <span class="port-led ${aps ? "on-10g" : ""}"></span>
      </div>
      <div class="port-speed">${r.temp_c}°C · ${aps ? `${aps} 个 AP` : "未配置 AP"}</div>
      <div class="port-rates">MT7990 · ${esc(ov.wifi.driver)}</div>
    </div>`;
  });
  $("#dash-ports").innerHTML = portTiles.concat(radios).join("");

  const ppeBound = Object.values(L.ppe || {}).reduce((a, p) => a + (p.bound || 0), 0);
  $("#dash-sys-summary").innerHTML = kv([
    ["型号", sys.model],
    ["系统", sys.os],
    ["内核", sys.kernel.split(" ").slice(2, 3).join(" ")],
    ["TCP / UDP", `${L.conntrack?.tcp ?? 0} / ${L.conntrack?.udp ?? 0}`],
    ["流卸载", `HW ${L.conntrack?.hw_offloaded ?? 0} · SW ${L.conntrack?.sw_offloaded ?? 0} · PPE 绑定 ${ppeBound}`],
    ["失败服务", `${(sys.failed_units || []).length}`],
  ]);
}

/* ==================== HARDWARE ACCELERATION ==================== */
async function loadAccel() {
  const d = await api("/api/accel");
  $("#accel-offload-mode").value = d.offload_mode;
  const badgeMap = { hw: ["PPE HW", "badge-ok"], sw: ["SW", "badge-primary"], off: ["OFF", ""] };
  const [bTxt, bCls] = badgeMap[d.offload_mode] || badgeMap.off;
  $("#accel-mode-badge").textContent = bTxt;
  $("#accel-mode-badge").className = "badge " + bCls;
  $("#accel-dev-checks").innerHTML = (d.candidates || []).map((dev) =>
    `<label class="switch-row"><input type="checkbox" class="accel-dev-cb" value="${esc(dev)}" ${(d.ppe_auto ? d.auto_devices : d.ppe_devices).includes(dev) ? "checked" : ""} ${d.ppe_auto ? "disabled" : ""} /> ${esc(dev)}</label>`
  ).join("");
  $("#accel-auto").checked = !!d.ppe_auto;
  $("#accel-live-note").textContent = d.offload_mode === "hw" && d.live_mode !== "hw" ? "SQM 限速开启中：硬件卸载暂时降为软件 Flowtable" : "";
  $("#accel-irq-balance").checked = !!d.irq_balance;
  const wwed = d.wifi_wed || {};
  $("#accel-wifi-wed").checked = !!wwed.enabled;
  $("#accel-wed-note").textContent = wwed.failed ? `上次开启 WED 时驱动加载卡住，已自动关闭（${wwed.failed}）；重新勾选可再试`
    : wwed.enabled && !wwed.active ? "已开启，Wi-Fi 驱动重新加载后生效"
    : !wwed.enabled && wwed.active ? "已关闭，Wi-Fi 驱动重新加载后生效"
    : wwed.active ? "运行中：Wi-Fi 流量走硬件转发" : "未启用：Wi-Fi 流量走软件 Flowtable";
  $("#accel-flowtable-box").textContent = d.live_flowtable || "(未加载 flowtable)";

  $("#sys-ip-fwd").checked = d.sysctls.ip_forward;
  $("#sys-ip6-fwd").checked = d.sysctls.ipv6_forward;
  $("#sys-ct-liberal").checked = d.sysctls.nf_conntrack_tcp_be_liberal;
  { const cur = d.sysctls.tcp_congestion_control || "cubic"; const av = [...new Set([...(d.sysctls.available_cc || []), "bbr", "cubic", cur])].filter((c) => ["bbr", "cubic", "reno"].includes(c));
    $("#sys-tcp-cc").innerHTML = av.map((c) => `<option value="${c}">${c}${(d.sysctls.available_cc || []).includes(c) ? "" : "（内核不支持）"}</option>`).join(""); $("#sys-tcp-cc").value = cur; }
  $("#sys-qdisc").value = d.sysctls.default_qdisc || "fq_codel";
  $("#sys-ct-max").value = d.sysctls.nf_conntrack_max || 65536;

  $("#accel-ppe-tbl").innerHTML = `<thead><tr><th>PPE</th><th>已绑定 (BND)</th><th>未绑定</th><th>总表项</th></tr></thead><tbody>` +
    Object.entries(d.ppe || {}).map(([k, v]) => `<tr><td>${esc(k)}</td><td><span class="badge ${v.bound ? "badge-ok" : ""}">${v.bound}</span></td><td>${v.unbound}</td><td>${v.total}</td></tr>`).join("") + `</tbody>`;
  $("#accel-irq-tbl").innerHTML = `<thead><tr><th>IRQ</th><th>设备</th><th>CPU0</th><th>CPU1</th><th>CPU2</th><th>CPU3</th><th>亲和</th></tr></thead><tbody>` +
    (d.irqs || []).map((x) => `<tr><td>${x.irq}</td><td>${esc(x.name)}</td><td>${x.cpus[0]}</td><td>${x.cpus[1]}</td><td>${x.cpus[2]}</td><td>${x.cpus[3]}</td><td>${esc(x.affinity)}</td></tr>`).join("") + `</tbody>`;

  let nicHtml = "";
  for (const [dev, feats] of Object.entries(d.nic_offloads || {})) {
    nicHtml += `<div class="muted mt-12">${esc(dev)} ${dev === "eth0" ? "(WAN)" : "(LAN)"}</div><div class="check-group">`;
    for (const [fname, info] of Object.entries(feats)) {
      nicHtml += `<label class="switch-row"><input type="checkbox" class="nic-feat-cb" data-dev="${esc(dev)}" data-feat="${esc(fname)}" ${info.on ? "checked" : ""} ${info.fixed ? "disabled" : ""} /> ${esc(fname)}</label>`;
    }
    nicHtml += `</div>`;
  }
  $("#accel-nic-offloads").innerHTML = nicHtml;
  $$(".nic-feat-cb").forEach((cb) => cb.addEventListener("change", async () => {
    const r = await post("/api/accel", { nic_feature: { dev: cb.dataset.dev, feature: cb.dataset.feat, on: cb.checked } });
    toast(r.ok ? "已更新" : (r.errors?.join("; ") || "失败"), !r.ok);
    loadAccel();
  }));

  const raw = Object.entries(d.ppe_raw || {}).map(([k, v]) => `# ${k}/entries (前 40 行)\n${v || "(空)"}`).join("\n\n");
  const wed = Object.entries(d.wed || {}).map(([k, v]) => `# wed0/${k}\n${v || "(空)"}`).join("\n\n");
  $("#accel-raw-debugfs").textContent = `${raw}\n\n${wed}`.trim() || "--";
}

/* ==================== CPU / FAN / LED ==================== */
async function loadCPU() {
  const d = await api("/api/cpu");
  $("#cpu-gov").innerHTML = (d.available_governors || []).map((g) => `<option value="${g}" ${g === d.governor ? "selected" : ""}>${g}</option>`).join("");
  const fOpts = (sel) => (d.available_frequencies_khz || []).map((f) => `<option value="${f}" ${f === sel ? "selected" : ""}>${Math.round(f / 1000)} MHz</option>`).join("");
  $("#cpu-min-freq").innerHTML = fOpts(d.min_freq_khz);
  $("#cpu-max-freq").innerHTML = fOpts(d.max_freq_khz);
  $("#cpu-cur-badge").textContent = `${Math.round(d.cur_freq_khz / 1000)} MHz · ${d.governor}`;

  const totalTicks = (d.time_in_state || []).reduce((a, t) => a + t.ticks, 0) || 1;
  $("#cpu-time-in-state").innerHTML = (d.time_in_state || []).map((t) => {
    const pct = (t.ticks / totalTicks) * 100;
    return `<div class="bar-row"><div class="bar-row-head"><span>${Math.round(t.freq_khz / 1000)} MHz</span><span>${pct.toFixed(1)}%</span></div>
      <div class="meter"><div class="meter-fill fill-kraft" style="width:${pct}%"></div></div></div>`;
  }).join("");

  const f = d.fan || {};
  $("#fan-mode").value = f.mode || "auto";
  $("#fan-pwm").value = f.pwm ?? 128;
  $("#fan-pwm-val").textContent = f.pwm ?? "--";
  $("#fan-rpm-badge").textContent = f.present ? `${f.rpm} RPM` : "无风扇";
  $("#fan-info").innerHTML = kv([
    ["转速", f.present ? `${f.rpm} RPM` : "--"],
    ["当前 PWM", f.present ? `${f.pwm} / 255` : "--"],
    ["pwm1_enable", f.pwm_enable ?? "--"],
    ["温控档位", f.cooling_max != null ? `${f.cooling_state} / ${f.cooling_max}` : "--"],
  ]);
  $("#fan-trips-tbl").innerHTML = `<thead><tr><th>#</th><th>温度</th><th>类型</th></tr></thead><tbody>` +
    (f.trips || []).map((t, i) => `<tr><td>${i}</td><td>${t.temp_c}°C</td><td><span class="badge ${t.type === "active" ? "badge-primary" : "badge-danger"}">${esc(t.type)}</span></td></tr>`).join("") + `</tbody>`;

  $("#cpu-core-controls").innerHTML = (d.cores || []).map((c) => `
    <div class="kv-item">
      <span><strong>CPU${c.id}</strong> · ${c.cur_freq_mhz} MHz</span>
      <label class="switch-row">
        <input type="checkbox" class="core-cb" data-id="${c.id}" ${c.online ? "checked" : ""} ${c.id === 0 || !d.hotplug_supported ? "disabled" : ""} />
        ${c.online ? "ON" : "OFF"}${d.hotplug_supported ? "" : ` <span class="muted">（固件不支持热插拔）</span>`}
      </label>
    </div>`).join("");
  $$(".core-cb").forEach((cb) => cb.addEventListener("change", async () => {
    const r = await post("/api/cpu", { core_online: { id: Number(cb.dataset.id), online: cb.checked } });
    toast(r.ok ? "已更新" : "失败", !r.ok);
    loadCPU();
  }));

  $("#led-controls").innerHTML = (d.leds || []).map((l) => `
    <div class="sub-card">
      <div class="card-header">
        <span class="inline-flex">${icon("lightbulb")} <strong>${esc(l.name)}</strong></span>
        <span class="badge ${l.brightness ? "badge-ok" : ""}">${esc(l.trigger)}</span>
      </div>
      <div class="inline-flex">
        <select class="led-trig-sel" data-led="${esc(l.name)}">
          ${(l.available_triggers || []).map((t) => `<option value="${esc(t)}" ${t === l.trigger ? "selected" : ""}>${esc(t)}</option>`).join("")}
        </select>
        <button class="btn btn-secondary btn-sm led-toggle" data-led="${esc(l.name)}" data-val="${l.brightness ? 0 : 1}">${l.brightness ? "关" : "开"}</button>
      </div>
    </div>`).join("");
  $$(".led-trig-sel").forEach((s) => s.addEventListener("change", async () => {
    await post("/api/cpu", { led: { name: s.dataset.led, trigger: s.value } });
    toast("已更新");
    loadCPU();
  }));
  $$(".led-toggle").forEach((b) => b.addEventListener("click", async () => {
    await post("/api/cpu", { led: { name: b.dataset.led, trigger: "none", brightness: Number(b.dataset.val) } });
    toast("已更新");
    loadCPU();
  }));

  const bt = d.buttons || {}, bc = bt.config || {}, live = bt.live || {};
  $("#btn-switch-action").value = bc.switch_action || "none";
  $("#btn-reset-action").value = bc.reset_action || "network";
  $("#btn-switch-invert").checked = !!bc.switch_invert;
  const badge = $("#btn-switch-badge");
  badge.textContent = bt.service !== "active" ? `服务 ${bt.service || "--"}` : (live.switch_engaged ? "拨钮：另一侧（生效）" : "拨钮：出厂位置");
  badge.className = `badge ${bt.service !== "active" ? "badge-danger" : (live.switch_engaged ? "badge-warn" : "badge-ok")}`;
  $("#buttons-info").innerHTML = kv([
    ["拨钮电平", live.switch_level == null ? "--" : `${live.switch_level}（${live.switch_level ? "出厂位置" : "另一侧"}）`],
    ["拨钮动作生效", live.switch_engaged ? (bc.switch_action === "none" ? "是（动作为「无」）" : "是") : "否"],
    ["Reset 键", live.reset_pressed ? "按下中" : "松开"],
    ["最近事件", live.last_event || "--"],
    ["上次恢复网络", live.last_reset || "--"],
    ["服务", bt.service || "--"],
  ]);
}

/* ==================== WI-FI ==================== */
async function loadWifi() {
  const d = await api("/api/wifi");
  const kpis = [["芯片", "MT7990", d.driver, "radio"]];
  for (const r of d.radios || []) kpis.push([`射频 ${r.name}`, `${r.temp_c}°C`, `限温 ${r.max_c}°C · 临界 ${r.crit_c}°C`, "thermometer"]);
  kpis.push(["监管域", d.country || "--", `${(d.interfaces || []).length} 个接口`, "globe"]);
  $("#wifi-kpis").innerHTML = kpis.map(([l, v, s, ic]) => `<div class="card kpi-card"><div class="kpi-head"><span class="kpi-label">${esc(l)}</span>${icon(ic, "ic-muted")}</div><div class="kpi-val" style="font-size:20px">${esc(v)}</div><div class="kpi-meta">${esc(s)}</div></div>`).join("");

  const rows = [];
  for (const p of d.phys || []) {
    for (const b of p.bands || []) {
      const std = [b.eht && "BE", b.he && "AX", b.vht && "AC", b.ht && "N"].filter(Boolean).join("/");
      rows.push(`<tr><td>${esc(p.name)}</td><td><strong>${esc(b.label)}</strong></td><td>${b.enabled}/${b.channels}</td>
        <td>${b.min_mhz ? `${b.min_mhz}–${b.max_mhz} MHz` : "-"}</td><td>${b.max_dbm} dBm</td><td><span class="badge ${b.eht ? "badge-ok" : "badge-primary"}">${esc(std || "-")}</span></td></tr>`);
    }
  }
  $("#wifi-bands-tbl").innerHTML = `<thead><tr><th>PHY</th><th>频段</th><th>可用信道</th><th>频率</th><th>最大功率</th><th>标准</th></tr></thead><tbody>${rows.join("") || "<tr><td colspan='6' class='muted'>--</td></tr>"}</tbody>`;
  $("#wifi-ifaces-tbl").innerHTML = `<thead><tr><th>接口</th><th>类型</th><th>SSID</th><th>信道</th><th>功率</th><th>终端</th></tr></thead><tbody>` +
    ((d.interfaces || []).map((i) => `<tr><td>${esc(i.name)}</td><td>${esc(i.type)}</td><td>${esc(i.ssid || "-")}</td><td>${esc(i.channel || "-")}</td><td>${esc(i.txpower || "-")}</td><td>${i.stations ?? "-"}</td></tr>`).join("")
      || "<tr><td colspan='6' class='muted'>未配置无线接口</td></tr>") + `</tbody>`;
  $("#wifi-country-badge").textContent = d.country || "--";
  const ds = d.driver_state || {};
  $("#wifi-driver-info").innerHTML = kv([
    ["驱动", ds.loaded ? "mt7996e 已加载" : (ds.disabled_reason ? "已自动跳过" : "未加载")],
    ["加载服务", ds.service || "--"],
    ...(ds.disabled_reason ? [["跳过原因", ds.disabled_reason]] : []),
    ...(ds.loading_since ? [["正在加载", `始于 ${ds.loading_since}`]] : []),
  ]);
  $("#btn-wifi-enable").classList.toggle("hidden", !ds.disabled_reason);
  $("#wifi-reg-box").textContent = d.regdom_raw || "--";
  $("#wifi-fw-box").textContent = [d.chip, d.pci, "", ...(d.firmware || [])].join("\n");
  renderWifiManager(d.manager || {});
  renderGuest(d.guest || {}, d.guest_stations || 0);
}

function renderGuest(g, n) {
  const editing = document.activeElement && ["guest-ssid", "guest-key", "guest-addr"].includes(document.activeElement.id);
  if (!editing) {
    $("#guest-en").checked = !!g.enabled;
    $("#guest-ssid").value = g.ssid || "";
    $("#guest-enc").value = g.encryption || "sae-mixed";
    $("#guest-key").value = g.key || "";
    $("#guest-addr").value = g.address || "192.168.27.1/24";
    $("#guest-2g").checked = (g.bands || []).includes("2g");
    $("#guest-5g").checked = (g.bands || []).includes("5g");
  }
  const b = $("#guest-badge");
  b.textContent = g.enabled ? `已启用 · ${n} 台` : "未启用";
  b.className = `badge ${g.enabled ? "badge-ok" : ""}`;
  $("#guest-info").innerHTML = kv([["状态", g.enabled ? "已启用" : "未启用"], ["网段", g.address || "-"], ["频段", (g.bands || []).map((x) => BAND_LABEL[x]).join(" + ") || "-"], ["在线终端", String(n)]]);
}

const CH_2G = Array.from({ length: 13 }, (_, i) => i + 1);
const CH_5G = [36, 40, 44, 48, 52, 56, 60, 64, 100, 104, 108, 112, 116, 120, 124, 128, 132, 136, 140, 144, 149, 153, 157, 161, 165];
const ENC_LABEL = { "sae-mixed": "WPA2/WPA3 混合（推荐）", psk2: "WPA2-PSK", sae: "WPA3-SAE", none: "无加密" };
const BAND_LABEL = { "2g": "2.4 GHz", "5g": "5 GHz" };

function fmtDur(s) {
  if (!s && s !== 0) return "-";
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60);
  return h ? `${h}h${String(m).padStart(2, "0")}m` : `${m}m${String(s % 60).padStart(2, "0")}s`;
}

function apBadge(ap) {
  if (!ap.enabled) return ["已关闭", ""];
  if (ap.up) return [`运行中 · 信道 ${ap.channel} / ${ap.width} MHz · ${(ap.stations || []).length} 台`, "badge-ok"];
  const log = (ap.log || []).join("\n");
  if (/DFS-CAC-START/.test(log) && !/DFS-CAC-COMPLETED/.test(log)) return ["雷达信道检测中（约 60 秒）", "badge-warn"];
  if (/ACS/.test(log) && !/AP-ENABLED/.test(log)) return ["自动选信道中…", "badge-warn"];
  if (ap.service === "activating" || ap.service === "active") return ["启动中…", "badge-warn"];
  return ["启动失败", "badge-danger"];
}

function renderWifiManager(m) {
  const cfg = m.config || { radios: {}, sta: {} };
  const aps = m.aps || {};
  const la = m.last_apply || {};
  const ab = $("#wifi-apply-badge");
  if (!m.driver_loaded) { ab.textContent = "驱动未加载"; ab.className = "badge badge-danger"; }
  else if (m.applying) { ab.textContent = "正在应用…"; ab.className = "badge badge-warn"; }
  else if (m.switch_off) { ab.textContent = "已被拨钮关闭"; ab.className = "badge badge-warn"; }
  else { ab.textContent = la.time ? `上次应用 ${la.time.slice(11)}${la.ok === false ? " · 有错误" : ""}` : "--"; ab.className = `badge ${la.ok === false ? "badge-danger" : "badge-primary"}`; }

  // don't wipe a form the user is editing
  const editing = document.activeElement && document.activeElement.closest && document.activeElement.closest("#wifi-ap-forms");
  if (!editing) {
    $("#wifi-ap-forms").innerHTML = ["2g", "5g"].map((band) => {
      const r = cfg.radios[band] || {}, ap = aps[band] || {};
      const [bt, bc] = apBadge(ap);
      const chans = band === "2g" ? CH_2G : CH_5G;
      const widths = band === "2g" ? [20, 40] : [20, 40, 80, 160];
      return `<div class="sub-card ap-form" data-band="${band}">
        <div class="card-header"><span class="inline-flex">${icon("radio")} <strong>${BAND_LABEL[band]}</strong> <span class="muted">${esc(ap.iface || "")}</span></span><span class="badge ${bc}">${esc(bt)}</span></div>
        <label class="switch-row mb-12"><input type="checkbox" class="ap-en" ${r.enabled ? "checked" : ""} /> 启用</label>
        <div class="form-grid-2">
          <div class="field"><label>SSID</label><input class="ap-ssid" maxlength="32" value="${esc(r.ssid || "")}" /></div>
          <div class="field"><label>加密</label><select class="ap-enc">${Object.entries(ENC_LABEL).map(([v, l]) => `<option value="${v}" ${v === r.encryption ? "selected" : ""}>${l}</option>`).join("")}</select></div>
          <div class="field"><label>密码（8-63 位）</label><input class="ap-key" type="password" maxlength="63" autocomplete="new-password" value="${esc(r.key || "")}" /></div>
          <div class="field"><label>信道</label><select class="ap-ch"><option value="auto" ${r.channel === "auto" ? "selected" : ""}>自动</option>${chans.map((c) => `<option value="${c}" ${c === r.channel ? "selected" : ""}>${c}${band === "5g" && c >= 52 && c <= 144 ? "（雷达）" : ""}</option>`).join("")}</select></div>
          <div class="field"><label>频宽</label><select class="ap-width">${widths.map((w) => `<option value="${w}" ${w === r.width ? "selected" : ""}>${w} MHz</option>`).join("")}</select></div>
          <div class="field"><label>无线标准</label><select class="ap-mode"><option value="be" ${(r.mode || "be") === "be" ? "selected" : ""}>Wi-Fi 7 (802.11be)</option><option value="ax" ${r.mode === "ax" ? "selected" : ""}>Wi-Fi 6 (802.11ax)</option></select></div>
          <div class="field"><label>发射功率${ap.txpower_dbm != null && ap.up ? `（当前 ${ap.txpower_dbm} dBm）` : ""}</label><select class="ap-tx">${TXPOWERS.map(([v, l]) => `<option value="${v}" ${v === (r.txpower || 0) ? "selected" : ""}>${l}</option>`).join("")}</select></div>
          <div class="field"><label>&nbsp;</label><label class="switch-row"><input type="checkbox" class="ap-hidden" ${r.hidden ? "checked" : ""} /> 隐藏 SSID</label></div>
        </div>
        <div class="btn-row"><button class="btn btn-primary btn-sm ap-save">保存并应用</button><button class="btn btn-ghost btn-sm ap-showkey">显示密码</button></div>
        ${ap.log && ap.log.length ? `<pre class="code-box mt-12">${esc(ap.log.join("\n"))}</pre>` : ""}
      </div>`;
    }).join("");
    $$(".ap-form").forEach((f) => {
      f.querySelector(".ap-showkey").addEventListener("click", () => { const k = f.querySelector(".ap-key"); k.type = k.type === "password" ? "text" : "password"; });
      f.querySelector(".ap-save").addEventListener("click", async () => {
        const ch = f.querySelector(".ap-ch").value;
        const r = await post("/api/wifi", {
          action: "save_ap", band: f.dataset.band,
          enabled: f.querySelector(".ap-en").checked,
          ssid: f.querySelector(".ap-ssid").value,
          encryption: f.querySelector(".ap-enc").value,
          key: f.querySelector(".ap-key").value,
          channel: ch === "auto" ? "auto" : Number(ch),
          width: Number(f.querySelector(".ap-width").value),
          hidden: f.querySelector(".ap-hidden").checked,
          mode: f.querySelector(".ap-mode").value,
          txpower: Number(f.querySelector(".ap-tx").value),
        });
        toast(r.ok ? "已保存，正在应用…" : r.error, !r.ok);
        if (r.ok) { document.activeElement.blur(); pollWifi(); }
      });
    });
  }

  const clients = [];
  for (const band of ["2g", "5g"]) for (const s of (aps[band] || {}).stations || []) clients.push({ band, ...s });
  $("#wifi-clients-badge").textContent = clients.length;
  $("#wifi-clients-tbl").innerHTML = `<thead><tr><th>频段</th><th>MAC</th><th>IP</th><th>信号</th><th>标准</th><th>速率 下/上</th><th>已连接</th><th>流量 收/发</th><th></th></tr></thead><tbody>` +
    (clients.map((c) => `<tr><td>${BAND_LABEL[c.band]}</td><td>${esc(c.mac)}</td><td>${esc(c.ip || "-")}</td>
      <td><span class="badge ${c.signal_dbm >= -60 ? "badge-ok" : (c.signal_dbm >= -75 ? "badge-warn" : "badge-danger")}">${c.signal_dbm ?? "-"} dBm</span></td>
      <td>${esc(c.mode || "-")} · ${c.width || "-"} MHz</td><td>${c.tx_rate ?? "-"} / ${c.rx_rate ?? "-"} Mbps</td><td>${fmtDur(c.connected_s)}</td>
      <td>${fmtBytes(c.tx_bytes || 0)} / ${fmtBytes(c.rx_bytes || 0)}</td><td><button class="btn btn-danger btn-sm" data-block-mac="${esc(c.mac)}">拉黑</button></td></tr>`).join("") || "<tr><td colspan='9' class='muted'>暂无终端</td></tr>") + `</tbody>`;
  renderWifiAdvanced(cfg, m);

  const sta = m.sta || {}, sc = cfg.sta || {};
  const editingSta = document.activeElement && ["sta-ssid", "sta-key"].includes(document.activeElement.id);
  if (!editingSta) {
    $("#sta-enabled").checked = !!sc.enabled;
    $("#sta-ssid").value = sc.ssid || "";
    $("#sta-key").value = sc.key || "";
    $("#sta-enc").value = sc.encryption || "auto";
    $("#sta-band").value = sc.band || "5g";
  }
  const sb = $("#wifi-sta-badge");
  if (!sc.enabled) { sb.textContent = "未启用"; sb.className = "badge"; }
  else if (sta.connected) { sb.textContent = `已连接 ${sta.ssid || ""}`; sb.className = "badge badge-ok"; }
  else { sb.textContent = sta.state ? `未连接（${sta.state}）` : "未连接"; sb.className = "badge badge-warn"; }
  $("#sta-info").innerHTML = kv(sc.enabled ? [
    ["状态", sta.connected ? "已连接" : (sta.state || "-")],
    ["上级 SSID", sta.ssid || sc.ssid || "-"],
    ["BSSID", sta.bssid || "-"],
    ["信道", sta.channel ? `${sta.channel}（${BAND_LABEL[sta.band] || ""}，${sta.width} MHz）` : "-"],
    ["信号", sta.signal_dbm != null ? `${sta.signal_dbm} dBm` : "-"],
    ["发送速率", sta.tx_rate ? `${sta.tx_rate} Mbps` : "-"],
    ["获得地址", sta.ipv4 || "-"],
    ["接口 / 服务", `${sta.iface || "wlsta0"} · ${sta.service || "-"}`],
  ] : [["状态", "未启用"]]);
}

let wifiPollTimer = null;
function pollWifi() {
  clearTimeout(wifiPollTimer);
  let n = 0;
  const tick = async () => {
    if (activeTab !== "wifi") return;
    await loadWifi().catch(() => {});
    if (++n < 12) wifiPollTimer = setTimeout(tick, 5000);
  };
  wifiPollTimer = setTimeout(tick, 2000);
}

/* ---------- Wi-Fi advanced: isolation, MAC filter, schedule ---------- */
const TXPOWERS = [[0, "自动（最大）"], [23, "23 dBm"], [20, "20 dBm"], [17, "17 dBm"], [15, "15 dBm"], [12, "12 dBm"], [9, "9 dBm"], [6, "6 dBm"]];
const DAY_LABEL = ["一", "二", "三", "四", "五", "六", "日"];
let wifiAdv = null;   // working copy of {isolate, macfilter, schedule} while the user edits

function renderWifiAdvanced(cfg, m) {
  // keep unsaved edits (typed values or a changed MAC list) across status refreshes
  if (!wifiAdv || (!wifiAdv.dirty && notEditing("#card-wifi-adv"))) {
    wifiAdv = { isolate: !!cfg.isolate, macfilter: JSON.parse(JSON.stringify(cfg.macfilter || { mode: "off", list: [] })),
      schedule: JSON.parse(JSON.stringify(cfg.schedule || { enabled: false, days: [1, 2, 3, 4, 5, 6, 7], off: "00:00", on: "07:00" })) };
    $("#wa-isolate").checked = wifiAdv.isolate;
    $("#wa-mf-mode").value = wifiAdv.macfilter.mode;
    $("#wa-sc-en").checked = !!wifiAdv.schedule.enabled;
    $("#wa-sc-off").value = wifiAdv.schedule.off;
    $("#wa-sc-on").value = wifiAdv.schedule.on;
    $("#wa-sc-days").innerHTML = DAY_LABEL.map((l, i) => `<label class="switch-row"><input type="checkbox" data-day="${i + 1}" ${wifiAdv.schedule.days.includes(i + 1) ? "checked" : ""} /> 周${l}</label>`).join("");
    renderMacList();
  }
  const b = $("#wifi-adv-badge");
  const parts = [];
  if (cfg.isolate) parts.push("隔离");
  if ((cfg.macfilter || {}).mode === "deny") parts.push(`黑名单 ${cfg.macfilter.list.length}`);
  if ((cfg.macfilter || {}).mode === "allow") parts.push(`白名单 ${cfg.macfilter.list.length}`);
  if ((cfg.schedule || {}).enabled) parts.push(m.schedule_off ? "定时关闭中" : `定时 ${cfg.schedule.off}-${cfg.schedule.on}`);
  b.textContent = parts.join(" · ") || "未启用";
  b.className = `badge ${m.schedule_off ? "badge-warn" : (parts.length ? "badge-primary" : "")}`;
}

function renderMacList() {
  const list = wifiAdv.macfilter.list;
  $("#wa-mf-tbl").innerHTML = `<thead><tr><th>MAC</th><th>备注</th><th></th></tr></thead><tbody>` +
    (list.map((e, i) => `<tr><td>${esc(e.mac)}</td><td>${esc(e.name || "")}</td><td><button class="btn btn-ghost btn-sm" data-mf-del="${i}">${icon("trash")}</button></td></tr>`).join("")
      || "<tr><td colspan='3' class='muted'>列表为空</td></tr>") + `</tbody>`;
}

function bindWifiAdvEvents() {
  $("#btn-wa-mf-add").addEventListener("click", () => {
    const mac = $("#wa-mf-mac").value.trim().toLowerCase().replace(/-/g, ":");
    if (!/^[0-9a-f]{2}(:[0-9a-f]{2}){5}$/.test(mac)) { toast("MAC 地址格式不对", true); return; }
    if (!wifiAdv.macfilter.list.some((e) => e.mac === mac)) wifiAdv.macfilter.list.push({ mac, name: $("#wa-mf-name").value.trim() });
    wifiAdv.dirty = true;
    $("#wa-mf-mac").value = $("#wa-mf-name").value = "";
    renderMacList();
  });
  $("#wa-mf-tbl").addEventListener("click", (ev) => {
    const btn = ev.target.closest("[data-mf-del]");
    if (!btn) return;
    wifiAdv.macfilter.list.splice(Number(btn.dataset.mfDel), 1);
    wifiAdv.dirty = true;
    renderMacList();
  });
  $("#btn-wa-save").addEventListener("click", async () => {
    const days = $$("#wa-sc-days input:checked").map((x) => Number(x.dataset.day));
    const body = {
      action: "save_extras", isolate: $("#wa-isolate").checked,
      macfilter: { mode: $("#wa-mf-mode").value, list: wifiAdv.macfilter.list },
      schedule: { enabled: $("#wa-sc-en").checked, off: $("#wa-sc-off").value, on: $("#wa-sc-on").value, days },
    };
    if (body.macfilter.mode === "allow" && !confirm("白名单模式：不在列表里的设备（包括你现在用的设备）都会被断开。确定？")) return;
    const r = await post("/api/wifi", body);
    toast(r.ok ? "已保存，正在应用…" : r.error, !r.ok);
    if (r.ok) { wifiAdv = null; document.activeElement.blur(); pollWifi(); }
  });
  $("#wifi-clients-tbl").addEventListener("click", async (ev) => {
    const btn = ev.target.closest("[data-block-mac]");
    if (!btn) return;
    const mac = btn.dataset.blockMac;
    if (!confirm(`把 ${mac} 加入黑名单并断开它？（之后可在「无线高级」里移除）`)) return;
    const r = await post("/api/wifi", { action: "block_mac", mac });
    toast(r.ok ? (r.live ? "已拉黑并断开" : "已拉黑，正在重启 AP…") : r.error, !r.ok);
    if (r.ok) { wifiAdv = null; pollWifi(); }
  });
}

/* ==================== SERVICES: WireGuard / SQM / UPnP / DDNS ==================== */
let svcState = null;
let ddnsEditId = null;
let wgConfText = "", wgConfName = "";
const DDNS_LABEL = {
  zone: "根域名（Zone，如 example.com）", record: "记录名（如 home 或 home.example.com）", token: "API Token",
  domain: "主域名（如 example.com）", rr: "主机记录（如 home，@ = 根域名）", key_id: "AccessKey ID", key_secret: "AccessKey Secret",
  server: "更新服务器（如 dynupdate.no-ip.com）", hostname: "完整域名", username: "用户名", password: "密码",
  url: "URL（[IP] 替换为地址，[HOST] 替换为域名）", host: "域名（显示用 / WireGuard 对外地址）",
};
const DDNS_LABEL_OVR = { dnspod: { token: "Token（格式 ID,Token）" }, duckdns: { domain: "子域名（xxx.duckdns.org 的 xxx）", token: "Token" },
  dynv6: { zone: "域名（如 myhome.dynv6.net）", token: "Token" } };
const fmtAgo = (s) => (s == null ? "从未" : (s < 120 ? `${s} 秒前` : (s < 7200 ? `${Math.round(s / 60)} 分钟前` : (s < 172800 ? `${Math.round(s / 3600)} 小时前` : `${Math.round(s / 86400)} 天前`))));

function svcBadge(sel, text, cls) { const b = $(sel); b.textContent = text; b.className = `badge ${cls || ""}`; }
function notEditing(rootSel) { const a = document.activeElement; return !(a && a.closest && a.closest(rootSel) && ["INPUT", "SELECT", "TEXTAREA"].includes(a.tagName)); }

async function loadServices() {
  const d = await api("/api/services");
  svcState = d;
  const wg = d.wg || {}, srv = wg.server || {}, cli = wg.client || {}, sqm = d.sqm || {}, up = d.upnp || {}, dd = d.ddns || {};
  const online = (srv.peers || []).filter((p) => p.online).length;
  $("#svc-kpis").innerHTML = [
    ["WireGuard 服务器", srv.enabled ? `${online}/${(srv.peers || []).length} 在线` : "关闭", srv.enabled ? `UDP ${srv.port}` : "", "lock"],
    ["WireGuard 客户端", cli.enabled ? (cli.connected ? "已连接" : "未连接") : "关闭", cli.enabled ? (cli.full_tunnel ? "全局" : "分流") : "", "network"],
    ["SQM", sqm.active ? "运行中" : (sqm.config && sqm.config.enabled ? "等待 WAN" : "关闭"), sqm.active ? `↓${(sqm.config.download / 1000) || "∞"} ↑${(sqm.config.upload / 1000) || "∞"} Mbit` : "", "gauge"],
    ["UPnP", up.service === "active" ? `${(up.mappings || []).length} 个映射` : "关闭", up.service === "active" ? up.ext_iface : "", "globe"],
  ].map(([l, v, s, ic]) => `<div class="card kpi-card"><div class="kpi-head"><span class="kpi-label">${esc(l)}</span>${icon(ic, "ic-muted")}</div><div class="kpi-val" style="font-size:20px">${esc(v)}</div><div class="kpi-meta">${esc(s)}</div></div>`).join("");

  // WireGuard server
  if (notEditing("#card-wg-srv")) {
    $("#wg-srv-en").checked = !!srv.enabled;
    $("#wg-srv-port").value = srv.port || 51820;
    $("#wg-srv-addr").value = srv.address || "10.8.0.1/24";
    $("#wg-srv-ep").value = srv.endpoint || "";
    $("#wg-srv-ep").placeholder = srv.suggest_endpoint ? `留空 = ${srv.suggest_endpoint}` : "如 myhome.example.com";
    $("#wg-srv-dns").value = srv.dns || "";
    $("#wg-srv-route").value = srv.client_route || "full";
  }
  svcBadge("#wg-srv-badge", srv.enabled ? (srv.up ? `运行中 · ${online} 在线` : "启动中…") : "未启用", srv.enabled ? (srv.up ? "badge-ok" : "badge-warn") : "");
  $("#wg-srv-info").innerHTML = kv([["接口", srv.up ? "wg0 已启动" : "-"], ["服务器公钥", srv.public_key || "-"],
    ["对外地址", srv.endpoint || srv.suggest_endpoint || "未设置"], ["客户端数", String((srv.peers || []).length)]]);
  $("#wg-peers-tbl").innerHTML = `<thead><tr><th>名称</th><th>VPN 地址</th><th>状态</th><th>来自</th><th>最近握手</th><th>流量 收/发</th><th></th></tr></thead><tbody>` +
    ((srv.peers || []).map((p) => `<tr><td><strong>${esc(p.name)}</strong>${p.routes ? `<div class="muted">${esc(p.routes)}</div>` : ""}</td><td>${esc(p.ip)}</td>
      <td><span class="badge ${!p.enabled ? "" : (p.online ? "badge-ok" : "")}">${!p.enabled ? "已停用" : (p.online ? "在线" : "离线")}</span></td>
      <td>${esc(p.endpoint || "-")}</td><td>${fmtAgo(p.handshake_ago)}</td><td>${fmtBytes(p.rx)} / ${fmtBytes(p.tx)}</td>
      <td class="btn-row"><button class="btn btn-secondary btn-sm" data-wg-conf="${p.id}" data-name="${esc(p.name)}">配置 / 二维码</button>
      <button class="btn btn-ghost btn-sm" data-wg-toggle="${p.id}" data-en="${p.enabled ? 0 : 1}">${p.enabled ? "停用" : "启用"}</button>
      <button class="btn btn-ghost btn-sm" data-wg-del="${p.id}" data-name="${esc(p.name)}">${icon("trash")}</button></td></tr>`).join("")
      || "<tr><td colspan='7' class='muted'>还没有客户端</td></tr>") + `</tbody>`;

  // WireGuard client
  if (notEditing("#card-wg-cli")) {
    $("#wg-cli-en").checked = !!cli.enabled;
    $("#wg-cli-priv").value = "";
    $("#wg-cli-priv").placeholder = cli.private_key_set ? "已设置（留空不改）" : "";
    $("#wg-cli-psk").value = "";
    $("#wg-cli-psk").placeholder = cli.preshared_key_set ? "已设置（留空不改）" : "可选";
    $("#wg-cli-addr").value = cli.address || "";
    $("#wg-cli-peer").value = cli.peer_public_key || "";
    $("#wg-cli-ep").value = cli.endpoint || "";
    $("#wg-cli-allowed").value = cli.allowed_ips || "0.0.0.0/0";
    $("#wg-cli-ka").value = cli.keepalive ?? 25;
    $("#wg-cli-mtu").value = cli.mtu || 1420;
  }
  svcBadge("#wg-cli-badge", cli.enabled ? (cli.connected ? "已连接" : "未连接（等待握手）") : "未启用", cli.enabled ? (cli.connected ? "badge-ok" : "badge-warn") : "");
  $("#wg-cli-info").innerHTML = kv(cli.enabled ? [["模式", cli.full_tunnel ? "全局（局域网 IPv4 全部走隧道）" : "分流（只路由 AllowedIPs）"],
    ["本机公钥", cli.public_key || "-"], ["服务器", cli.endpoint_live || cli.endpoint || "-"], ["最近握手", fmtAgo(cli.handshake_ago)],
    ["流量 收/发", `${fmtBytes(cli.rx || 0)} / ${fmtBytes(cli.tx || 0)}`]] : [["状态", "未启用"]]);

  // SQM
  const sc = sqm.config || {};
  if (notEditing("#card-sqm")) {
    $("#sqm-en").checked = !!sc.enabled;
    $("#sqm-down").value = (sc.download || 0) / 1000;
    $("#sqm-up").value = (sc.upload || 0) / 1000;
    $("#sqm-ovh").value = sc.overhead || "ethernet";
    $("#sqm-ds").value = sc.diffserv || "diffserv4";
    $("#sqm-nat").checked = sc.nat !== false;
  }
  svcBadge("#sqm-badge", sqm.active ? `运行中 · ${sqm.active_dev}` : (sc.enabled ? "等待 WAN" : "未启用"), sqm.active ? "badge-ok" : (sc.enabled ? "badge-warn" : ""));
  const dir = (x) => (x && x.packets != null ? `${fmtBytes(x.bytes)} · 丢 ${x.drops} · 峰值延迟 ${Math.max(0, ...(x.tins || []).map((t) => t.pk_delay_us)) / 1000} ms` : "-");
  $("#sqm-info").innerHTML = kv(sqm.active ? [["WAN 接口", sqm.active_dev], ["上传", dir(sqm.upload)], ["下载", dir(sqm.download)]] : [["WAN 接口", sqm.wan_dev || "-"]]);

  // UPnP
  const uc = up.config || {};
  if (notEditing("#card-upnp")) {
    $("#upnp-en").checked = !!uc.enabled;
    $("#upnp-pmp").checked = uc.natpmp !== false;
    $("#upnp-secure").checked = uc.secure_mode !== false;
    $("#upnp-min").value = uc.port_min || 1024;
    $("#upnp-max").value = uc.port_max || 65535;
  }
  svcBadge("#upnp-badge", up.service === "active" ? `运行中 · WAN ${up.ext_iface}` : (uc.enabled ? up.service : "未启用"), up.service === "active" ? "badge-ok" : (uc.enabled ? "badge-danger" : ""));
  $("#upnp-tbl").innerHTML = `<thead><tr><th>协议</th><th>外部端口</th><th>内网地址</th><th>说明</th><th>剩余</th></tr></thead><tbody>` +
    ((up.mappings || []).map((x) => `<tr><td>${esc(x.proto)}</td><td>${x.ext_port}</td><td>${esc(x.ip)}:${x.int_port}</td><td>${esc(x.desc)}</td><td>${x.expires_in == null ? "永久" : fmtDur(Math.max(0, x.expires_in))}</td></tr>`).join("")
      || "<tr><td colspan='5' class='muted'>暂无映射</td></tr>") + `</tbody>`;

  // DDNS
  const provs = dd.providers || {};
  if (!$("#ddns-provider").options.length) {
    $("#ddns-provider").innerHTML = Object.entries(provs).map(([k, v]) => `<option value="${k}">${esc(v.label)}</option>`).join("");
    ddnsFillForm(null);
  }
  const ents = dd.entries || [];
  svcBadge("#ddns-badge", ents.length ? `${ents.filter((e) => e.enabled).length} 个启用` : "未配置", ents.some((e) => e.enabled) ? "badge-primary" : "");
  const stCell = (e, t) => { const s = (e.state || {})[t]; if (!s) return "-"; return `<span class="badge ${s.ok ? "badge-ok" : "badge-danger"}">${s.ok ? esc(s.ip) : "失败"}</span> <span class="muted">${esc(s.msg || "")} · ${fmtAgo(Math.floor(Date.now() / 1000) - s.time)}</span>`; };
  $("#ddns-tbl").innerHTML = `<thead><tr><th>域名</th><th>服务商</th><th>IPv4</th><th>IPv6</th><th></th></tr></thead><tbody>` +
    (ents.map((e) => `<tr><td><strong>${esc(e.host_display || e.host || "-")}</strong>${e.enabled ? "" : ' <span class="badge">停用</span>'}</td><td>${esc((provs[e.provider] || {}).label || e.provider)}</td>
      <td>${e.ipv4 ? stCell(e, "A") : "-"}</td><td>${e.ipv6 ? stCell(e, "AAAA") : "-"}</td>
      <td class="btn-row"><button class="btn btn-secondary btn-sm" data-ddns-run="${e.id}">立即更新</button><button class="btn btn-ghost btn-sm" data-ddns-edit="${e.id}">编辑</button><button class="btn btn-ghost btn-sm" data-ddns-del="${e.id}">${icon("trash")}</button></td></tr>`).join("")
      || "<tr><td colspan='5' class='muted'>还没有 DDNS 记录</td></tr>") + `</tbody>`;
}

function ddnsFillForm(e) {
  ddnsEditId = e ? e.id : null;
  $("#ddns-form-title").textContent = e ? `编辑 ${e.host_display || ""}` : "添加";
  $("#btn-ddns-new").classList.toggle("hidden", !e);
  if (e) $("#ddns-provider").value = e.provider;
  $("#ddns-src").value = e ? e.ip_source || "web" : "web";
  $("#ddns-v4").checked = e ? !!e.ipv4 : true;
  $("#ddns-v6").checked = e ? !!e.ipv6 : false;
  $("#ddns-en").checked = e ? !!e.enabled : true;
  ddnsRenderFields(e);
}

function ddnsRenderFields(e) {
  const p = $("#ddns-provider").value;
  const prov = ((svcState || {}).ddns || {}).providers || {};
  const def = prov[p] || { fields: [], secrets: [] };
  const fields = p === "custom" ? ["host", ...def.fields] : def.fields;
  $("#ddns-fields").innerHTML = fields.map((f) => {
    const secret = def.secrets.includes(f);
    const val = e && e.provider === p && !secret ? (e[f] || "") : "";
    const ph = secret && e && e[f + "_set"] ? "已设置（留空不改）" : "";
    const label = (DDNS_LABEL_OVR[p] || {})[f] || DDNS_LABEL[f] || f;
    return `<div class="field"><label>${esc(label)}</label><input data-ddns-f="${f}" ${secret ? 'type="password" autocomplete="new-password"' : ""} value="${esc(val)}" placeholder="${ph}" /></div>`;
  }).join("");
}

function wgShowConf(name, r) {
  wgConfText = r.conf; wgConfName = name;
  $("#wg-peer-conf-title").textContent = `${name} 的配置`;
  $("#wg-peer-text").textContent = r.conf;
  $("#wg-peer-qr").innerHTML = r.svg || "<div class='muted'>二维码生成失败</div>";
  const svg = $("#wg-peer-qr svg");
  if (svg) { svg.removeAttribute("width"); svg.removeAttribute("height"); svg.style.width = "100%"; svg.style.height = "auto"; }
  $("#wg-peer-conf").classList.remove("hidden");
}

function bindServicesEvents() {
  const svc = (body) => post("/api/services", body);
  const after = (r, msg) => { toast(r.ok ? msg : (r.error || r.firewall_error || "失败"), !r.ok); if (r.ok) { document.activeElement.blur(); setTimeout(loadServices, 1200); } };
  $("#btn-wg-srv-save").addEventListener("click", async () => {
    after(await svc({ service: "wg", action: "save_server", enabled: $("#wg-srv-en").checked, port: Number($("#wg-srv-port").value),
      address: $("#wg-srv-addr").value.trim(), endpoint: $("#wg-srv-ep").value.trim(), dns: $("#wg-srv-dns").value.trim(), client_route: $("#wg-srv-route").value }), "已保存");
  });
  $("#btn-wg-peer-add").addEventListener("click", async () => {
    const name = $("#wg-peer-name").value.trim();
    if (!name) { toast("请填写名称", true); return; }
    const r = await svc({ service: "wg", action: "add_peer", name, routes: $("#wg-peer-routes").value.trim() });
    after(r, "已添加");
    if (r.ok) {
      $("#wg-peer-name").value = $("#wg-peer-routes").value = "";
      const c = await svc({ service: "wg", action: "peer_conf", id: r.id });
      if (c.ok) wgShowConf(name, c); else toast(c.error, true);
    }
  });
  $("#wg-peers-tbl").addEventListener("click", async (ev) => {
    const b = ev.target.closest("button");
    if (!b) return;
    if (b.dataset.wgConf) {
      const c = await svc({ service: "wg", action: "peer_conf", id: b.dataset.wgConf });
      if (c.ok) wgShowConf(b.dataset.name, c); else toast(c.error, true);
    } else if (b.dataset.wgToggle) {
      after(await svc({ service: "wg", action: "toggle_peer", id: b.dataset.wgToggle, enabled: b.dataset.en === "1" }), "已更新");
    } else if (b.dataset.wgDel) {
      if (!confirm(`删除客户端 ${b.dataset.name}？它将无法再连接。`)) return;
      after(await svc({ service: "wg", action: "del_peer", id: b.dataset.wgDel }), "已删除");
      $("#wg-peer-conf").classList.add("hidden");
    }
  });
  $("#btn-wg-conf-close").addEventListener("click", () => $("#wg-peer-conf").classList.add("hidden"));
  $("#btn-wg-conf-dl").addEventListener("click", () => {
    const a = document.createElement("a");
    a.href = URL.createObjectURL(new Blob([wgConfText], { type: "text/plain" }));
    a.download = `${wgConfName.replace(/[^\w一-龥-]+/g, "_") || "wg"}.conf`;
    a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 1000);
  });
  $("#btn-wg-cli-import").addEventListener("click", async () => {
    const text = $("#wg-cli-import").value;
    if (!text.trim()) { toast("先粘贴配置内容", true); return; }
    const r = await svc({ service: "wg", action: "import_client", text, enabled: $("#wg-cli-en").checked });
    after(r, "已导入");
    if (r.ok) $("#wg-cli-import").value = "";
  });
  $("#btn-wg-cli-save").addEventListener("click", async () => {
    const body = { service: "wg", action: "save_client", enabled: $("#wg-cli-en").checked, address: $("#wg-cli-addr").value.trim(),
      peer_public_key: $("#wg-cli-peer").value.trim(), endpoint: $("#wg-cli-ep").value.trim(), allowed_ips: $("#wg-cli-allowed").value.trim(),
      keepalive: Number($("#wg-cli-ka").value || 0), mtu: Number($("#wg-cli-mtu").value || 1420) };
    if ($("#wg-cli-priv").value.trim()) body.private_key = $("#wg-cli-priv").value.trim();
    if ($("#wg-cli-psk").value.trim()) body.preshared_key = $("#wg-cli-psk").value.trim();
    after(await svc(body), "已保存");
  });
  $("#btn-sqm-save").addEventListener("click", async () => {
    const r = await svc({ service: "sqm", enabled: $("#sqm-en").checked, download: Math.round(Number($("#sqm-down").value || 0) * 1000),
      upload: Math.round(Number($("#sqm-up").value || 0) * 1000), overhead: $("#sqm-ovh").value, diffserv: $("#sqm-ds").value, nat: $("#sqm-nat").checked });
    after(r, "已应用");
  });
  $("#btn-upnp-save").addEventListener("click", async () => {
    after(await svc({ service: "upnp", enabled: $("#upnp-en").checked, natpmp: $("#upnp-pmp").checked, secure_mode: $("#upnp-secure").checked,
      port_min: Number($("#upnp-min").value), port_max: Number($("#upnp-max").value) }), "已应用");
  });
  $("#btn-upnp-clear").addEventListener("click", async () => {
    if (!confirm("清除所有 UPnP 端口映射？")) return;
    after(await svc({ service: "upnp", action: "clear" }), "已清除");
  });
  $("#ddns-provider").addEventListener("change", () => ddnsRenderFields(null));
  $("#btn-ddns-new").addEventListener("click", () => ddnsFillForm(null));
  $("#btn-ddns-save").addEventListener("click", async () => {
    const body = { service: "ddns", action: "save", id: ddnsEditId, provider: $("#ddns-provider").value, ip_source: $("#ddns-src").value,
      ipv4: $("#ddns-v4").checked, ipv6: $("#ddns-v6").checked, enabled: $("#ddns-en").checked };
    $$("[data-ddns-f]").forEach((i) => { body[i.dataset.ddnsF] = i.value.trim(); });
    const btn = $("#btn-ddns-save");
    btn.disabled = true;
    const r = await svc(body).finally(() => { btn.disabled = false; });
    if (!r.ok) { toast(r.error, true); return; }
    const res = Object.values((r.run || {}).results || {});
    const bad = res.find((x) => !x.ok);
    toast(bad ? `已保存，但更新失败：${bad.msg}` : "已保存并更新", !!bad);
    ddnsFillForm(null);
    setTimeout(loadServices, 300);
  });
  $("#ddns-tbl").addEventListener("click", async (ev) => {
    const b = ev.target.closest("button");
    if (!b) return;
    if (b.dataset.ddnsRun) {
      b.disabled = true;
      const r = await svc({ service: "ddns", action: "run", id: b.dataset.ddnsRun });
      const bad = Object.values((r.run || {}).results || {}).find((x) => !x.ok);
      toast(bad ? `更新失败：${bad.msg}` : "已更新", !!bad);
      loadServices();
    } else if (b.dataset.ddnsEdit) {
      ddnsFillForm(((svcState.ddns || {}).entries || []).find((e) => e.id === b.dataset.ddnsEdit));
    } else if (b.dataset.ddnsDel) {
      if (!confirm("删除这条 DDNS 记录？（服务商那边的 DNS 记录不会被删除）")) return;
      after(await svc({ service: "ddns", action: "delete", id: b.dataset.ddnsDel }), "已删除");
    }
  });
}

/* ==================== PORTS ==================== */
async function loadPorts() {
  const d = await api("/api/ports");
  $("#ports-tbl").innerHTML = `<thead><tr><th>端口</th><th>链路</th><th>速率协商</th><th>RX / TX</th><th>错包 / 丢包</th><th>MTU</th><th>操作</th></tr></thead><tbody>` +
    (d.ports || []).map((p) => `<tr>
      <td><strong>${esc(p.name)}</strong> <span class="muted">${esc(p.role)}</span></td>
      <td><span class="badge ${p.carrier ? "badge-ok" : ""}">${esc(p.carrier ? `${fmtSpeed(p.speed_mbps)} ${p.duplex}` : (p.admin_up ? "无连接" : "已关闭"))}</span></td>
      <td><select class="port-spd-sel" data-port="${esc(p.name)}" style="width:96px;padding:4px">
        <option value="">--</option><option value="auto">自动</option><option value="2500">≤2.5G</option><option value="1000">≤1G</option><option value="100">≤100M</option>
      </select></td>
      <td>${fmtBytes(p.rx_bytes)} / ${fmtBytes(p.tx_bytes)}</td>
      <td>${p.rx_errors + p.tx_errors} / ${p.rx_dropped + p.tx_dropped}</td>
      <td><div class="inline-flex"><input type="number" class="input-sm port-mtu" data-port="${esc(p.name)}" value="${p.mtu}" min="576" max="9000" style="width:78px" /><button class="btn btn-ghost btn-sm port-mtu-btn" data-port="${esc(p.name)}">设</button></div></td>
      <td>${p.name === "eth1" ? `<span class="muted">管理口</span>` :
        `<button class="btn btn-sm ${p.admin_up ? "btn-danger" : "btn-primary"} port-state-btn" data-port="${esc(p.name)}" data-up="${p.admin_up ? 0 : 1}">${p.admin_up ? "关闭" : "开启"}</button>`}</td>
    </tr>`).join("") + `</tbody>`;

  $("#ports-detail").innerHTML = (d.ports || []).map((p) => `
    <div class="card">
      <div class="card-header"><h3>${esc(p.role)} · ${esc(p.name)}</h3><span class="badge ${p.carrier ? "badge-ok" : ""}">${esc(p.operstate)}</span></div>
      <div class="kv-list">${kv([
        ["PHY", p.phy],
        ["PHY 驱动", p.phy_driver || "-"],
        ...(p.phy_temp_c != null ? [["PHY 温度", `${p.phy_temp_c}°C`]] : []),
        ["MAC", p.mac],
        ["IP", p.ips.join(", ") || "-"],
        ["自协商", p.autoneg || "-"],
        ["通告速率", p.advertised || "-"],
        ["对端通告", p.partner || "-"],
        ["链路变化次数", p.carrier_changes],
        ["包数 RX / TX", `${p.rx_packets} / ${p.tx_packets}`],
      ])}</div>
      <div class="check-group mt-12">
        <label class="switch-row"><input type="checkbox" class="port-pause" data-port="${esc(p.name)}" data-dir="rx" ${p.pause.rx ? "checked" : ""} /> RX Pause</label>
        <label class="switch-row"><input type="checkbox" class="port-pause" data-port="${esc(p.name)}" data-dir="tx" ${p.pause.tx ? "checked" : ""} /> TX Pause</label>
        ${p.eee != null ? `<label class="switch-row"><input type="checkbox" class="port-eee" data-port="${esc(p.name)}" ${p.eee ? "checked" : ""} /> EEE 节能</label>` : ""}
      </div>
    </div>`).join("");

  const refresh = (r, okMsg) => { toast(r.ok ? okMsg : (r.error || "失败"), !r.ok); setTimeout(loadPorts, 800); };
  $$(".port-spd-sel").forEach((s) => s.addEventListener("change", async () => {
    if (!s.value) return;
    if (s.dataset.port === "eth1" && !confirm("修改 LAN 口速率会让当前连接短暂断开，继续？")) return;
    refresh(await post("/api/ports", { action: "port_speed", port: s.dataset.port, mode: s.value }), "已下发");
  }));
  $$(".port-state-btn").forEach((b) => b.addEventListener("click", async () => {
    refresh(await post("/api/ports", { action: "port_state", port: b.dataset.port, admin_up: b.dataset.up === "1" }), "已更新");
  }));
  $$(".port-mtu-btn").forEach((b) => b.addEventListener("click", async () => {
    const v = Number($(`.port-mtu[data-port="${b.dataset.port}"]`).value);
    refresh(await post("/api/ports", { action: "mtu", port: b.dataset.port, mtu: v }), "MTU 已更新");
  }));
  $$(".port-pause").forEach((cb) => cb.addEventListener("change", async () => {
    const port = cb.dataset.port;
    const rx = $(`.port-pause[data-port="${port}"][data-dir="rx"]`).checked;
    const tx = $(`.port-pause[data-port="${port}"][data-dir="tx"]`).checked;
    refresh(await post("/api/ports", { action: "pause", port, rx, tx }), "已更新");
  }));
  $$(".port-eee").forEach((cb) => cb.addEventListener("change", async () => {
    refresh(await post("/api/ports", { action: "eee", port: cb.dataset.port, on: cb.checked }), "已更新");
  }));
}

/* ==================== STORAGE ==================== */
async function loadStorage() {
  const d = await api("/api/storage");
  const u = d.ubi || {}, n = d.nand || {};
  const root = (d.mounts || []).find((m) => m.mountpoint === "/") || {};
  $("#storage-kpis").innerHTML = [
    ["根分区 UBIFS", `${root.percent ?? "--"}%`, `${fmtBytes(root.used)} / ${fmtBytes(root.total)}`, "hard-drive"],
    ["UBI 擦除块", `${u.total_eraseblocks ?? "--"}`, `每块 ${fmtBytes(u.eraseblock_size)} · 空闲 ${u.avail_eraseblocks ?? 0}`, "database"],
    ["坏块", `${u.bad_peb_count ?? 0}`, `预留 ${u.reserved_for_bad ?? 0} · NAND 坏块 ${n.bad_blocks ?? 0}`, "shield"],
    ["磨损 / ECC", `EC ${u.max_ec ?? "--"}`, `纠错位 ${n.corrected_bits ?? 0} · ECC 失败 ${n.ecc_failures ?? 0}`, "activity"],
  ].map(([l, v, s, ic]) => `<div class="card kpi-card"><div class="kpi-head"><span class="kpi-label">${esc(l)}</span>${icon(ic, "ic-muted")}</div><div class="kpi-val" style="font-size:20px">${esc(v)}</div><div class="kpi-meta">${esc(s)}</div></div>`).join("");

  $("#ubi-vol-tbl").innerHTML = `<thead><tr><th>卷</th><th>名称</th><th>大小</th><th>LEB</th><th>类型</th></tr></thead><tbody>` +
    (d.volumes || []).map((v) => `<tr><td>${esc(v.id)}</td><td><strong>${esc(v.name)}</strong></td><td>${fmtBytes(v.bytes)}</td><td>${v.lebs}</td><td>${esc(v.type)}</td></tr>`).join("") + `</tbody>`;
  $("#mtd-tbl").innerHTML = `<thead><tr><th>设备</th><th>名称</th><th>大小</th><th>属性</th></tr></thead><tbody>` +
    (d.mtd || []).map((m) => `<tr><td>${esc(m.dev)}</td><td>${esc(m.name)}</td><td>${fmtBytes(m.size)}</td><td><span class="badge ${m.readonly ? "" : "badge-primary"}">${m.readonly ? "只读" : "可写"}</span></td></tr>`).join("") + `</tbody>`;
  $("#flash-box").textContent = (d.flash || []).join("\n") || "--";

  $("#mounts-list").innerHTML = (d.mounts || []).map((m) => `
    <div class="bar-row">
      <div class="bar-row-head">
        <span><strong>${esc(m.mountpoint)}</strong> ${fmtBytes(m.used)} / ${fmtBytes(m.total)}</span>
        <div class="inline-flex">
          <span>${m.percent}%</span>
          ${m.mountpoint.startsWith("/mnt/") ? `<button class="btn btn-secondary btn-sm trim-btn" data-mp="${esc(m.mountpoint)}">TRIM</button>
          <button class="btn btn-danger btn-sm umount-btn" data-mp="${esc(m.mountpoint)}">卸载</button>` : ""}
        </div>
      </div>
      <div class="meter"><div class="meter-fill ${m.percent > 85 ? "fill-danger" : "fill-ok"}" style="width:${m.percent}%"></div></div>
    </div>`).join("");
  $$(".trim-btn").forEach((b) => b.addEventListener("click", async () => {
    const r = await post("/api/storage", { action: "fstrim", mountpoint: b.dataset.mp });
    toast(r.ok ? (r.output || "完成") : r.error, !r.ok);
  }));
  $$(".umount-btn").forEach((b) => b.addEventListener("click", async () => {
    const r = await post("/api/storage", { action: "umount", mountpoint: b.dataset.mp });
    toast(r.ok ? "已卸载" : r.error, !r.ok); loadStorage();
  }));

  const rows = [];
  const walk = (arr, depth = 0) => {
    for (const x of arr || []) {
      const isSd = /^\/dev\/sd[a-z]\d*$/.test(x.path || "");
      rows.push(`<tr><td>${"&nbsp;&nbsp;".repeat(depth)}${esc(x.name)}</td><td>${esc(x.size)}</td><td>${esc(x.type)}</td><td>${esc(x.fstype || "-")}</td><td>${esc(x.model || x.label || "-")}</td><td>${esc(x.mountpoint || "-")}</td>
        <td>${isSd && !x.mountpoint ? `<div class="inline-flex">
          <button class="btn btn-primary btn-sm usb-mount" data-dev="${esc(x.path)}" data-persist="0">挂载</button>
          <button class="btn btn-secondary btn-sm usb-mount" data-dev="${esc(x.path)}" data-persist="1">挂载+fstab</button>
          <button class="btn btn-danger btn-sm usb-fmt" data-dev="${esc(x.path)}">格式化</button></div>` : ""}</td></tr>`);
      if (x.children) walk(x.children, depth + 1);
    }
  };
  walk(d.blockdevices);
  $("#usb-tbl").innerHTML = `<thead><tr><th>设备</th><th>容量</th><th>类型</th><th>FS</th><th>型号/卷标</th><th>挂载</th><th>操作</th></tr></thead><tbody>${rows.join("") || "<tr><td colspan='7' class='muted'>未插入 USB 存储</td></tr>"}</tbody>`;
  $$(".usb-mount").forEach((b) => b.addEventListener("click", async () => {
    const name = b.dataset.dev.replace("/dev/", "");
    const r = await post("/api/storage", { action: "mount", device: b.dataset.dev, mountpoint: `/mnt/${name}`, persist_fstab: b.dataset.persist === "1" });
    toast(r.ok ? `已挂载到 /mnt/${name}` : r.error, !r.ok); loadStorage();
  }));
  $$(".usb-fmt").forEach((b) => b.addEventListener("click", async () => {
    if (!confirm(`确认把 ${b.dataset.dev} 格式化为 ext4？上面的数据会全部丢失。`)) return;
    const r = await post("/api/storage", { action: "format_ext4", device: b.dataset.dev, label: "usb" });
    toast(r.ok ? "已格式化" : r.error, !r.ok); loadStorage();
  }));
}

/* ==================== NETWORK ==================== */
let netState = null;
const LINK_LABEL = { wired: "有线", "2g": "2.4G", "5g": "5G" };

async function loadNetwork() {
  const d = await api("/api/network");
  const net = d.net || {};
  const cfg = net.config || {};
  const w = cfg.wan || {}, lan = cfg.lan || {}, v6 = cfg.ipv6 || {}, dns = cfg.dns || {};
  netState = net;
  const wan = net.wan || {};
  const online = (net.clients || []).filter((c) => c.online).length;
  const kpis = [
    ["WAN", wan.up ? (wan.ipv4[0] || wan.ipv6[0] || "已连接") : (wan.l3 ? "未连接" : "无（仅无线中继）"),
      wan.l3 ? `${wan.l3} · ${({ dhcp: "DHCP", static: "静态", pppoe: "PPPoE" })[w.proto] || w.proto}` : "", "globe"],
    ["LAN", lan.address || "--", `DHCP ${lan.dhcp ? "开" : "关"} · 租期 ${lan.lease_hours} 小时`, "network"],
    ["在线终端", String(online), `共 ${(net.clients || []).length} 台记录`, "radio"],
    ["IPv6", v6.enabled ? ((net.lan_ipv6 || [])[0] || "无前缀") : "已关闭", v6.enabled ? `WAN ${(wan.ipv6 || []).length ? "已获取" : "未获取"}` : "", "globe"],
  ];
  $("#net-kpis").innerHTML = kpis.map(([l, v, s, ic]) => `<div class="card kpi-card"><div class="kpi-head"><span class="kpi-label">${esc(l)}</span>${icon(ic, "ic-muted")}</div><div class="kpi-val" style="font-size:18px">${esc(v)}</div><div class="kpi-meta">${esc(s)}</div></div>`).join("");

  const editing = document.activeElement && document.activeElement.closest && document.activeElement.closest("#tab-network .card") && ["INPUT", "SELECT"].includes(document.activeElement.tagName);
  if (!editing) {
    $("#net-wan-port").value = cfg.wan_port || "eth0";
    $("#net-wan-proto").value = w.proto || "dhcp";
    $("#net-wan-addr").value = w.address || "";
    $("#net-wan-gw").value = w.gateway || "";
    $("#net-wan-dns").value = w.dns || "";
    $("#net-wan-user").value = w.pppoe_user || "";
    $("#net-wan-pass").value = "";
    $("#net-wan-pass").placeholder = w.pppoe_pass_set ? "已保存（留空不修改）" : "";
    $("#net-wan-svc").value = w.pppoe_service || "";
    $("#net-wan-vlan").value = w.vlan || 0;
    $("#net-wan-mtu").value = w.mtu || 0;
    $("#net-wan-mac").value = w.macaddr || "";
    $("#net-lan-addr").value = lan.address || "";
    $("#net-lan-dhcp").checked = !!lan.dhcp;
    $("#net-lan-offset").value = lan.pool_offset;
    $("#net-lan-size").value = lan.pool_size;
    $("#net-lan-lease").value = lan.lease_hours;
    $("#net-lan-dns").value = lan.dns || "";
    $("#net-v6-en").checked = !!v6.enabled;
    $("#net-v6-pd").value = String(v6.pd_length || 60);
    $("#dns-upstream").value = dns.upstream || "";
    $("#dns-domain").value = dns.domain || "lan";
  }
  netWanProtoToggle();

  const wb = $("#net-wan-badge");
  wb.textContent = !wan.l3 ? "无 WAN 口" : (wan.up ? "已连接" : "未连接");
  wb.className = `badge ${!wan.l3 ? "" : (wan.up ? "badge-ok" : "badge-warn")}`;
  const r = net.roles || {};
  $("#net-wan-info").innerHTML = kv([
    ["WAN 口 / 接口", r.wan_port ? `${r.wan_port}${r.wan_l2 !== r.wan_port ? ` → ${r.wan_l2}` : ""}${r.wan_l3 !== r.wan_l2 ? ` → ${r.wan_l3}` : ""}` : "无"],
    ["LAN 口", (r.lan_ports || []).join(" + ") + " + Wi-Fi（br-lan）"],
    ["IPv4", (wan.ipv4 || []).join(", ") || "-"],
    ["网关", wan.gateway || "-"],
    ["IPv6", (wan.ipv6 || []).join(", ") || "-"],
    ...(w.proto === "pppoe" ? [["PPPoE 服务", wan.pppoe || "-"]] : []),
  ]);
  const pl = $("#net-pppoe-log");
  pl.classList.toggle("hidden", w.proto !== "pppoe" || !(wan.pppoe_log || []).length);
  pl.textContent = (wan.pppoe_log || []).join("\n");

  const v6b = $("#net-v6-badge");
  v6b.textContent = !v6.enabled ? "已关闭" : ((net.lan_ipv6 || []).length ? "LAN 已分配前缀" : "LAN 无前缀");
  v6b.className = `badge ${!v6.enabled ? "" : ((net.lan_ipv6 || []).length ? "badge-ok" : "badge-warn")}`;
  $("#net-v6-info").innerHTML = kv([["WAN IPv6", (wan.ipv6 || []).join(", ") || "-"], ["LAN IPv6", (net.lan_ipv6 || []).join(", ") || "-"]]);

  const clients = net.clients || [];
  $("#net-clients-badge").textContent = `${clients.filter((c) => c.online).length} 在线`;
  $("#net-clients-tbl").innerHTML = `<thead><tr><th>名称</th><th>MAC</th><th>IPv4</th><th>IPv6</th><th>网络</th><th>连接</th><th>状态</th><th></th></tr></thead><tbody>` +
    (clients.map((c, i) => `<tr>
      <td><strong>${esc(c.name || "-")}</strong></td><td>${esc(c.mac)}</td><td>${esc(c.ipv4 || "-")}${c.static_ip ? ` <span class="badge badge-primary">静态</span>` : ""}</td>
      <td>${esc((c.ipv6 || []).slice(0, 2).join(" ") || "-")}</td>
      <td>${c.net === "guest" ? `<span class="badge badge-warn">访客</span>` : "LAN"}</td>
      <td>${esc(LINK_LABEL[c.link] || c.link)}${c.signal_dbm != null ? ` · ${c.signal_dbm} dBm` : ""}</td>
      <td><span class="badge ${c.online ? "badge-ok" : ""}">${c.online ? "在线" : "离线"}</span></td>
      <td class="inline-flex"><button class="btn btn-ghost btn-sm cl-name" data-i="${i}">改名</button>${c.net !== "guest" && !c.static_ip && c.ipv4 ? `<button class="btn btn-secondary btn-sm cl-bind" data-i="${i}">固定 IP</button>` : ""}</td>
    </tr>`).join("") || "<tr><td colspan='8' class='muted'>暂无终端</td></tr>") + `</tbody>`;
  $$(".cl-name").forEach((b) => b.addEventListener("click", async () => {
    const c = clients[Number(b.dataset.i)];
    const name = prompt(`给 ${c.mac} 起个名字（留空 = 清除）`, c.name || "");
    if (name === null) return;
    const r = await post("/api/network", { action: "alias", mac: c.mac, name: name.trim() });
    toast(r.ok ? "已保存" : r.error, !r.ok); loadNetwork();
  }));
  $$(".cl-bind").forEach((b) => b.addEventListener("click", async () => {
    const c = clients[Number(b.dataset.i)];
    const host = prompt(`把 ${c.mac} 固定为 ${c.ipv4}。主机名（可选，字母数字和 -）：`, (c.name || "").replace(/[^A-Za-z0-9-]/g, ""));
    if (host === null) return;
    const r = await post("/api/network", { action: "lease_add", mac: c.mac, ip: c.ipv4, name: host.trim() });
    toast(r.ok ? "已固定" : r.error, !r.ok); setTimeout(loadNetwork, 1500);
  }));

  $("#net-leases-tbl").innerHTML = `<thead><tr><th>MAC</th><th>IP</th><th>主机名</th><th></th></tr></thead><tbody>` +
    ((cfg.static_leases || []).map((l) => `<tr><td>${esc(l.mac)}</td><td>${esc(l.ip)}</td><td>${esc(l.name || "-")}</td>
      <td><button class="btn btn-danger btn-sm ls-del" data-mac="${esc(l.mac)}">${icon("trash")}</button></td></tr>`).join("")
      || "<tr><td colspan='4' class='muted'>无</td></tr>") + `</tbody>`;
  $$(".ls-del").forEach((b) => b.addEventListener("click", async () => {
    const r = await post("/api/network", { action: "lease_del", mac: b.dataset.mac });
    toast(r.ok ? "已删除" : r.error, !r.ok); setTimeout(loadNetwork, 1500);
  }));

  $("#net-hosts-tbl").innerHTML = `<thead><tr><th>名称</th><th>IP</th><th></th></tr></thead><tbody>` +
    ((dns.hosts || []).map((h, i) => `<tr><td>${esc(h.name)}</td><td>${esc(h.ip)}</td>
      <td><button class="btn btn-danger btn-sm dh-del" data-i="${i}">${icon("trash")}</button></td></tr>`).join("")
      || "<tr><td colspan='3' class='muted'>无</td></tr>") + `</tbody>`;
  $$(".dh-del").forEach((b) => b.addEventListener("click", async () => {
    const hosts = (dns.hosts || []).filter((_, i) => i !== Number(b.dataset.i));
    const r = await post("/api/network", { action: "save_dns", upstream: dns.upstream || "", domain: dns.domain || "lan", hosts });
    toast(r.ok ? "已删除" : r.error, !r.ok); setTimeout(loadNetwork, 1500);
  }));

  $("#net-routes-tbl").innerHTML = `<thead><tr><th>目标</th><th>网关</th><th>接口</th><th>Metric</th><th></th></tr></thead><tbody>` +
    (d.routes || []).map((rt) => `<tr>
      <td>${esc(rt.dst)}</td><td>${esc(rt.gateway || "-")}</td><td>${esc(rt.dev || "-")}</td><td>${rt.metric ?? "-"}</td>
      <td>${rt.protocol !== "kernel" && rt.family !== "6" ? `<button class="btn btn-danger btn-sm rt-del" data-dst="${esc(rt.dst)}">${icon("trash")}</button>` : ""}</td>
    </tr>`).join("") + `</tbody>`;
  $$(".rt-del").forEach((b) => b.addEventListener("click", async () => {
    const r2 = await post("/api/network", { action: "route_del", dst: b.dataset.dst });
    toast(r2.ok ? "已删除" : r2.error, !r2.ok); loadNetwork();
  }));
  $("#net-neigh-tbl").innerHTML = `<thead><tr><th>IP</th><th>MAC</th><th>接口</th><th>状态</th></tr></thead><tbody>` +
    (d.neighbors || []).map((n) => `<tr><td>${esc(n.ip)}</td><td>${esc(n.mac)}</td><td>${esc(n.dev)}</td><td>${esc(n.state)}</td></tr>`).join("") + `</tbody>`;
  const ifs = ["br-lan", ...(r.wan_l3 ? [r.wan_l3] : []), ...((cfg.guest || {}).enabled ? ["br-guest"] : [])];
  const cur = $("#diag-iface").value;
  $("#diag-iface").innerHTML = `<option value="">默认</option>` + ifs.map((i) => `<option value="${i}">${i}</option>`).join("");
  $("#diag-iface").value = ifs.includes(cur) ? cur : "";
}

function netWanProtoToggle() {
  const p = $("#net-wan-proto").value;
  $("#net-wan-static").classList.toggle("hidden", p !== "static");
  $("#net-wan-pppoe").classList.toggle("hidden", p !== "pppoe");
}

function netRollbackRedirect(r, what) {
  if (!r.rollback_seconds) return false;
  const url = `${location.protocol}//${r.new_ip}/`;
  alert(`${what}\n请在 ${r.rollback_seconds} 秒内用 ${url} 重新打开页面并点「确认」，否则会自动恢复原来的设置。`);
  setTimeout(() => { location.href = url; }, 4000);
  return true;
}

function bindNetworkEvents() {
  $("#net-wan-proto").addEventListener("change", netWanProtoToggle);
  $("#btn-net-save-wan").addEventListener("click", async () => {
    const body = {
      action: "save_wan", proto: $("#net-wan-proto").value, address: $("#net-wan-addr").value.trim(),
      gateway: $("#net-wan-gw").value.trim(), dns: $("#net-wan-dns").value.trim(),
      pppoe_user: $("#net-wan-user").value.trim(), pppoe_service: $("#net-wan-svc").value.trim(),
      vlan: Number($("#net-wan-vlan").value || 0), mtu: Number($("#net-wan-mtu").value || 0), macaddr: $("#net-wan-mac").value.trim(),
    };
    if ($("#net-wan-pass").value) body.pppoe_pass = $("#net-wan-pass").value;
    const r = await post("/api/network", body);
    toast(r.ok ? "已保存，正在重新连接 WAN…" : r.error, !r.ok);
    if (r.ok) setTimeout(loadNetwork, 6000);
  });
  $("#btn-net-save-ports").addEventListener("click", async () => {
    const v = $("#net-wan-port").value;
    const lanPorts = v === "eth0" ? "eth1" : (v === "eth1" ? "eth0" : "eth0 + eth1");
    if (!confirm(`切换后 WAN 口 = ${v === "none" ? "无" : v}，LAN 口 = ${lanPorts}。\n如果电脑插在要变成 WAN 的口上会断开，请把网线换到 LAN 口。\n120 秒内要重新打开页面确认，否则自动恢复。继续？`)) return;
    const r = await post("/api/network", { action: "save_ports", wan_port: v });
    if (!r.ok) { toast(r.error, true); return; }
    if (!netRollbackRedirect(r, `WAN 口已切换为 ${v === "none" ? "无" : v}。`)) { toast("未变化"); loadNetwork(); }
  });
  $("#btn-net-save-lan").addEventListener("click", async () => {
    const newAddr = $("#net-lan-addr").value.trim();
    const r = await post("/api/network", {
      action: "save_lan", address: newAddr, dhcp_server: $("#net-lan-dhcp").checked, lease_hours: Number($("#net-lan-lease").value),
      pool_offset: Number($("#net-lan-offset").value), pool_size: Number($("#net-lan-size").value), dns: $("#net-lan-dns").value.trim(),
    });
    if (!r.ok) { toast(r.error, true); return; }
    if (!netRollbackRedirect(r, `LAN 已改为 ${r.new_ip}，电脑需要重新获取 IP。`)) { toast("已保存"); setTimeout(loadNetwork, 2000); }
  });
  $("#btn-net-save-v6").addEventListener("click", async () => {
    const r = await post("/api/network", { action: "save_ipv6", enabled: $("#net-v6-en").checked, pd_length: Number($("#net-v6-pd").value) });
    toast(r.ok ? "已保存" : r.error, !r.ok); if (r.ok) setTimeout(loadNetwork, 5000);
  });
  $("#btn-ls-add").addEventListener("click", async () => {
    const r = await post("/api/network", { action: "lease_add", mac: $("#ls-mac").value.trim(), ip: $("#ls-ip").value.trim(), name: $("#ls-name").value.trim() });
    toast(r.ok ? "已添加" : r.error, !r.ok); if (r.ok) { $("#ls-mac").value = $("#ls-ip").value = $("#ls-name").value = ""; setTimeout(loadNetwork, 1500); }
  });
  $("#btn-dns-save").addEventListener("click", async () => {
    const hosts = ((netState && netState.config.dns) || {}).hosts || [];
    const r = await post("/api/network", { action: "save_dns", upstream: $("#dns-upstream").value.trim(), domain: $("#dns-domain").value.trim() || "lan", hosts });
    toast(r.ok ? "已保存" : r.error, !r.ok); if (r.ok) setTimeout(loadNetwork, 1500);
  });
  $("#btn-dh-add").addEventListener("click", async () => {
    const dns = (netState && netState.config.dns) || {};
    const hosts = [...(dns.hosts || []), { name: $("#dh-name").value.trim(), ip: $("#dh-ip").value.trim() }];
    const r = await post("/api/network", { action: "save_dns", upstream: dns.upstream || "", domain: dns.domain || "lan", hosts });
    toast(r.ok ? "已添加" : r.error, !r.ok); if (r.ok) { $("#dh-name").value = $("#dh-ip").value = ""; setTimeout(loadNetwork, 1500); }
  });
}

/* ==================== FIREWALL ==================== */
async function loadFirewall() {
  const [d, ct] = await Promise.all([api("/api/firewall"), api("/api/conntrack?limit=150")]);
  fwState = d.config;
  ctCache = ct.entries || [];

  $("#fw-nat").checked = !!fwState.nat_enabled;
  $("#fw-syn").checked = !!fwState.syn_flood_protect;
  $("#fw-mss").checked = !!fwState.mss_clamping;
  $("#fw-ping").checked = !!fwState.wan_allow_ping;
  $("#fw-ssh").checked = !!fwState.wan_allow_ssh;
  $("#fw-webui").checked = !!fwState.wan_allow_webui;
  $("#fw-nat-type").value = fwState.nat_type === "nat1" ? "nat1" : "nat3";
  const fc = d.fullcone || [];
  $("#fw-fc-box").classList.toggle("hidden", fwState.nat_type !== "nat1");
  $("#fw-fc-count").textContent = `当前全锥形映射 ${fc.length} 条`;
  $("#fw-fc-tbl").innerHTML = fc.length ? `<thead><tr><th>外部端口 (UDP)</th><th>局域网设备</th><th>剩余</th></tr></thead><tbody>` +
    fc.slice(0, 100).map((m) => `<tr><td>${esc(m.ext_port)}</td><td>${esc(m.ip)}:${esc(m.port)}</td><td>${m.expires != null ? (m.expires < 120 ? `${m.expires} 秒` : `${Math.round(m.expires / 60)} 分钟`) : "-"}</td></tr>`).join("") + `</tbody>` : "";

  $("#fw-pf-tbl").innerHTML = `<thead><tr><th>名称</th><th>协议</th><th>入接口</th><th>外部端口</th><th>目标</th><th></th></tr></thead><tbody>` +
    (fwState.port_forwards || []).map((pf, idx) => `<tr>
      <td>${esc(pf.name || "-")}</td><td>${esc(pf.proto)}</td><td>${esc(pf.in_iface)}</td><td>${esc(pf.ext_port)}</td><td>${esc(pf.dest_ip)}:${esc(pf.dest_port)}</td>
      <td><button class="btn btn-danger btn-sm pf-del" data-idx="${idx}">${icon("trash")}</button></td>
    </tr>`).join("") + `</tbody>`;
  $$(".pf-del").forEach((b) => b.addEventListener("click", async () => {
    fwState.port_forwards.splice(Number(b.dataset.idx), 1);
    const r = await post("/api/firewall", fwState);
    toast(r.ok ? "已删除" : r.error, !r.ok); loadFirewall();
  }));

  $("#fw-cr-tbl").innerHTML = `<thead><tr><th>名称</th><th>链</th><th>动作</th><th>协议</th><th>源</th><th>端口</th><th></th></tr></thead><tbody>` +
    (fwState.custom_rules || []).map((cr, idx) => `<tr>
      <td>${esc(cr.name || "-")}</td><td>${esc(cr.chain)}</td><td><span class="badge ${cr.action === "accept" ? "badge-ok" : "badge-danger"}">${esc(cr.action)}</span></td>
      <td>${esc(cr.proto)}</td><td>${esc(cr.src_ip || "*")}</td><td>${esc(cr.dst_port || "*")}</td>
      <td><button class="btn btn-danger btn-sm cr-del" data-idx="${idx}">${icon("trash")}</button></td>
    </tr>`).join("") + `</tbody>`;
  $$(".cr-del").forEach((b) => b.addEventListener("click", async () => {
    fwState.custom_rules.splice(Number(b.dataset.idx), 1);
    const r = await post("/api/firewall", fwState);
    toast(r.ok ? "已删除" : r.error, !r.ok); loadFirewall();
  }));

  $("#fw-listen-tbl").innerHTML = `<thead><tr><th>协议</th><th>监听</th><th>进程</th><th>PID</th></tr></thead><tbody>` +
    (d.listening_ports || []).map((p) => `<tr><td>${esc(p.proto)}</td><td>${esc(p.local)}</td><td>${esc(p.process)}</td><td>${p.pid || "-"}</td></tr>`).join("") + `</tbody>`;

  renderConntrack();
  $("#fw-ruleset-box").textContent = d.ruleset || "";
}

function renderConntrack() {
  const q = ($("#ct-filter")?.value || "").trim().toLowerCase();
  const list = q ? ctCache.filter((c) => `${c.src}:${c.sport} ${c.dst}:${c.dport} ${c.proto}`.toLowerCase().includes(q)) : ctCache;
  $("#fw-ct-tbl").innerHTML = `<thead><tr><th>协议</th><th>源</th><th>目的</th><th>状态</th><th>加速</th></tr></thead><tbody>` +
    list.slice(0, 80).map((c) => `<tr>
      <td>${esc(c.proto)}</td><td>${esc(c.src)}:${esc(c.sport)}</td><td>${esc(c.dst)}:${esc(c.dport)}</td>
      <td>${esc(c.state || "-")}</td>
      <td>${c.hw_offloaded ? `<span class="badge badge-ok">PPE HW</span>` : (c.sw_offloaded ? `<span class="badge badge-primary">SW</span>` : `<span class="badge">CPU</span>`)}</td>
    </tr>`).join("") + `</tbody>`;
}

/* ==================== SHELL ==================== */
function getShellUrl() {
  const proto = location.protocol === "https:" ? "https:" : "http:";
  return `${proto}//${location.hostname}:7681/`;
}

function ensureShell(force = false) {
  const url = getShellUrl();
  $("#btn-shell-popout").href = url;
  if (!shellLoaded || force) {
    $("#shell-frame").src = url;
    shellLoaded = true;
  }
}

/* ==================== SYSTEM ==================== */
async function loadSystem() {
  const d = await api("/api/system");
  $("#sys-info-list").innerHTML = kv([
    ["主机名", d.hostname],
    ["型号", d.model],
    ["系统", d.os],
    ["内核", d.kernel],
    ["救援标记 /rescue", d.rescue_flag ? "存在（下次启动进救援模式）" : "无"],
    ["硬件看门狗", d.watchdog || "--"],
    ["上次安全模式", d.last_safe_mode || "无（危险操作均正常完成）"],
    ["失败服务", (d.failed_units || []).length ? d.failed_units.join(", ") : "0"],
  ]);
  $("#sys-mtd-box").textContent = `${d.mtd || ""}\n\ncmdline: ${d.cmdline || ""}`;
  loadLogs("dmesg");
}

async function loadLogs(src) {
  const d = await api(`/api/logs?source=${encodeURIComponent(src)}&lines=120`);
  $("#sys-logs-box").textContent = d.text || "--";
}

/* ==================== NAVIGATION & EVENTS ==================== */
function switchTab(tab) {
  activeTab = tab;
  $$(".nav-item").forEach((b) => b.classList.toggle("active", b.dataset.tab === tab));
  $$(".tab-pane").forEach((p) => p.classList.toggle("active", p.id === `tab-${tab}`));
  $("#page-title").textContent = TAB_TITLES[tab] || tab;
  $("#sidebar").classList.remove("open");

  const loaders = {
    dashboard: () => { loadDashboardStatic(); refreshTelemetry(); },
    accel: loadAccel, cpu: loadCPU, wifi: loadWifi, ports: loadPorts, storage: loadStorage,
    network: loadNetwork, services: loadServices, firewall: loadFirewall, shell: () => ensureShell(false), system: loadSystem,
  };
  const fn = loaders[tab];
  if (fn) Promise.resolve(fn()).catch((e) => { if (e.message !== "Unauthorized") toast(`加载失败: ${e.message}`, true); });
}

function bindEvents() {
  $$(".nav-item").forEach((b) => b.addEventListener("click", () => switchTab(b.dataset.tab)));
  $("#btn-menu").addEventListener("click", () => $("#sidebar").classList.toggle("open"));
  $("#btn-theme").addEventListener("click", () => {
    const cur = document.documentElement.getAttribute("data-theme") || "light";
    applyTheme(cur === "dark" ? "light" : "dark");
  });

  $("#login-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    $("#login-error").textContent = "";
    const res = await fetch("/api/auth/login", {
      method: "POST", credentials: "same-origin",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ username: $("#login-user").value, password: $("#login-pass").value }),
    });
    const d = await res.json();
    if (d.ok) {
      $("#login-overlay").classList.add("hidden");
      initApp();
    } else {
      $("#login-error").textContent = d.error || "登录失败";
    }
  });
  $("#btn-logout").addEventListener("click", async () => {
    await api("/api/auth/logout", { method: "POST" });
    $("#login-overlay").classList.remove("hidden");
  });

  // acceleration
  $("#btn-accel-save").addEventListener("click", async () => {
    const devs = $$(".accel-dev-cb:checked").map((x) => x.value);
    const body = { offload_mode: $("#accel-offload-mode").value, ppe_auto: $("#accel-auto").checked };
    if (!body.ppe_auto) body.ppe_devices = devs;
    const r = await post("/api/accel", body);
    toast(r.ok ? "已应用" : (r.errors?.join("; ") || "失败"), !r.ok);
    loadAccel();
  });
  $("#accel-auto").addEventListener("change", () => {
    $$(".accel-dev-cb").forEach((x) => { x.disabled = $("#accel-auto").checked; });
  });
  $("#accel-wifi-wed").addEventListener("change", async (e) => {
    if (!confirm("切换 Wi-Fi 硬件加速需要重新加载无线驱动，所有 Wi-Fi 连接会断开约 30 秒，继续？")) {
      e.target.checked = !e.target.checked;
      return;
    }
    const r = await post("/api/accel", { wifi_wed: e.target.checked });
    toast(r.ok ? "正在重新加载 Wi-Fi 驱动…" : (r.errors?.join("; ") || "失败"), !r.ok);
    setTimeout(loadAccel, 35000);
  });
  $("#accel-irq-balance").addEventListener("change", async () => {
    const r = await post("/api/accel", { irq_balance: $("#accel-irq-balance").checked });
    toast(r.ok ? "已更新中断亲和" : "失败", !r.ok);
    loadAccel();
  });
  $("#btn-accel-save-sysctl").addEventListener("click", async () => {
    const r = await post("/api/accel", {
      ip_forward: $("#sys-ip-fwd").checked,
      ipv6_forward: $("#sys-ip6-fwd").checked,
      nf_conntrack_tcp_be_liberal: $("#sys-ct-liberal").checked,
      tcp_congestion_control: $("#sys-tcp-cc").value,
      default_qdisc: $("#sys-qdisc").value,
      nf_conntrack_max: Number($("#sys-ct-max").value),
    });
    toast(r.ok ? "已保存" : (r.errors?.join("; ") || "失败"), !r.ok);
    loadAccel();
  });
  $("#btn-accel-refresh").addEventListener("click", loadAccel);

  // cpu & fan
  $$("[data-cpu-preset]").forEach((b) => b.addEventListener("click", async () => {
    const r = await post("/api/cpu", { preset: b.dataset.cpuPreset });
    toast(r.ok ? "已应用" : "失败", !r.ok);
    loadCPU();
  }));
  $("#btn-cpu-apply").addEventListener("click", async () => {
    const r = await post("/api/cpu", {
      governor: $("#cpu-gov").value,
      min_freq_khz: Number($("#cpu-min-freq").value),
      max_freq_khz: Number($("#cpu-max-freq").value),
    });
    toast(r.ok ? "已应用" : (r.errors?.join("; ") || "失败"), !r.ok);
    loadCPU();
  });
  $("#btn-cpu-rps-on").addEventListener("click", async () => { await post("/api/cpu", { rps_enable: true }); toast("RPS 已开启"); });
  $("#btn-cpu-rps-off").addEventListener("click", async () => { await post("/api/cpu", { rps_enable: false }); toast("RPS 已关闭"); });
  $("#fan-pwm").addEventListener("input", () => { $("#fan-pwm-val").textContent = $("#fan-pwm").value; });
  $("#btn-fan-apply").addEventListener("click", async () => {
    const r = await post("/api/cpu", { fan: { mode: $("#fan-mode").value, pwm: Number($("#fan-pwm").value) } });
    toast(r.ok ? "风扇已更新" : (r.error || r.errors?.join("; ") || "失败"), !r.ok);
    setTimeout(loadCPU, 1500);
  });

  // wifi
  $("#btn-wifi-country").addEventListener("click", async () => {
    const r = await post("/api/wifi", { country: $("#wifi-country").value });
    toast(r.ok ? "监管域已更新并保存" : r.error, !r.ok);
    loadWifi();
  });
  $("#btn-sta-showkey").addEventListener("click", () => { const k = $("#sta-key"); k.type = k.type === "password" ? "text" : "password"; });
  $("#btn-sta-save").addEventListener("click", async () => {
    const r = await post("/api/wifi", {
      action: "save_sta", enabled: $("#sta-enabled").checked, ssid: $("#sta-ssid").value,
      key: $("#sta-key").value, encryption: $("#sta-enc").value, band: $("#sta-band").value,
    });
    toast(r.ok ? "已保存，正在连接（最多约 30 秒）…" : r.error, !r.ok);
    if (r.ok) { document.activeElement.blur(); pollWifi(); }
  });
  $("#btn-sta-scan").addEventListener("click", async () => {
    const b = $("#btn-sta-scan");
    b.disabled = true; b.textContent = "扫描中…";
    try {
      const r = await post("/api/wifi", { action: "scan" });
      if (!r.ok) { toast(r.error || "扫描失败", true); return; }
      $("#sta-scan-wrap").classList.remove("hidden");
      $("#sta-scan-tbl").innerHTML = `<thead><tr><th>SSID</th><th>频段</th><th>信道</th><th>信号</th><th>加密</th><th></th></tr></thead><tbody>` +
        (r.networks || []).map((n, i) => `<tr><td><strong>${esc(n.ssid)}</strong></td><td>${BAND_LABEL[n.band]}</td><td>${n.channel}</td>
          <td><span class="badge ${n.signal_dbm >= -60 ? "badge-ok" : (n.signal_dbm >= -75 ? "badge-warn" : "badge-danger")}">${n.signal_dbm} dBm</span></td>
          <td>${esc(n.security)}</td><td><button class="btn btn-secondary btn-sm sta-pick" data-i="${i}">选择</button></td></tr>`).join("") + `</tbody>`;
      $$(".sta-pick").forEach((p) => p.addEventListener("click", () => {
        const n = r.networks[Number(p.dataset.i)];
        $("#sta-ssid").value = n.ssid;
        $("#sta-band").value = n.band;
        $("#sta-enc").value = n.security === "open" ? "none" : "auto";
        $("#sta-enabled").checked = true;
        $("#sta-key").value = "";
        $("#sta-key").focus();
      }));
    } finally {
      b.disabled = false; b.textContent = "扫描";
    }
  });
  $("#btn-guest-showkey").addEventListener("click", () => { const k = $("#guest-key"); k.type = k.type === "password" ? "text" : "password"; });
  $("#btn-guest-save").addEventListener("click", async () => {
    const bands = [...($("#guest-2g").checked ? ["2g"] : []), ...($("#guest-5g").checked ? ["5g"] : [])];
    const r = await post("/api/network", { action: "save_guest", enabled: $("#guest-en").checked, ssid: $("#guest-ssid").value,
      encryption: $("#guest-enc").value, key: $("#guest-key").value, address: $("#guest-addr").value.trim(), bands });
    toast(r.ok ? "已保存，正在应用…" : r.error, !r.ok);
    if (r.ok) { document.activeElement.blur(); pollWifi(); }
  });
  $("#btn-buttons-save").addEventListener("click", async () => {
    const r = await post("/api/cpu", { buttons: {
      switch_action: $("#btn-switch-action").value, reset_action: $("#btn-reset-action").value, switch_invert: $("#btn-switch-invert").checked,
    } });
    toast(r.ok ? "已保存" : (r.error || "失败"), !r.ok);
    setTimeout(loadCPU, 800);
  });
  $("#btn-wifi-enable").addEventListener("click", async () => {
    if (!confirm("重新尝试加载 Wi-Fi 驱动？如果再次卡死，下次开机会再次自动跳过。")) return;
    const r = await post("/api/wifi", { action: "enable_driver" });
    toast(r.ok ? "正在加载 Wi-Fi 驱动…" : r.error, !r.ok);
    setTimeout(loadWifi, 15000);
  });

  // network
  bindNetworkEvents();
  bindWifiAdvEvents();
  bindServicesEvents();
  $("#btn-rt-add").addEventListener("click", async () => {
    const r = await post("/api/network", { action: "route_add", dst: $("#rt-dst").value, gateway: $("#rt-gw").value, dev: $("#rt-dev").value });
    toast(r.ok ? "已添加" : r.error, !r.ok); loadNetwork();
  });
  $("#btn-diag-ping").addEventListener("click", async () => {
    $("#diag-output").textContent = "...";
    const r = await post("/api/network", { action: "diag_ping", host: $("#diag-host").value, iface: $("#diag-iface").value });
    $("#diag-output").textContent = r.output || r.error || "--";
  });

  // firewall
  $("#btn-fw-save-opts").addEventListener("click", async () => {
    if (!fwState) return;
    fwState.nat_enabled = $("#fw-nat").checked;
    fwState.syn_flood_protect = $("#fw-syn").checked;
    fwState.mss_clamping = $("#fw-mss").checked;
    fwState.wan_allow_ping = $("#fw-ping").checked;
    fwState.wan_allow_ssh = $("#fw-ssh").checked;
    fwState.wan_allow_webui = $("#fw-webui").checked;
    fwState.nat_type = $("#fw-nat-type").value;
    const r = await post("/api/firewall", fwState);
    toast(r.ok ? "已应用" : r.error, !r.ok); loadFirewall();
  });
  $("#btn-pf-add").addEventListener("click", async () => {
    if (!fwState) return;
    fwState.port_forwards.push({
      name: $("#pf-name").value || "rule",
      proto: $("#pf-proto").value,
      in_iface: $("#pf-iface").value,
      ext_port: $("#pf-ext").value.trim(),
      dest_ip: $("#pf-dip").value.trim(),
      dest_port: ($("#pf-dport").value || $("#pf-ext").value).trim(),
      enabled: true,
    });
    const r = await post("/api/firewall", fwState);
    toast(r.ok ? "已添加" : r.error, !r.ok); loadFirewall();
  });
  $("#btn-cr-add").addEventListener("click", async () => {
    if (!fwState) return;
    fwState.custom_rules.push({
      name: $("#cr-name").value || "rule",
      chain: $("#cr-chain").value,
      action: $("#cr-action").value,
      proto: $("#cr-proto").value,
      src_ip: $("#cr-src").value.trim(),
      dst_port: $("#cr-dport").value.trim(),
      enabled: true,
    });
    const r = await post("/api/firewall", fwState);
    toast(r.ok ? "已添加" : r.error, !r.ok); loadFirewall();
  });
  $("#ct-filter").addEventListener("input", renderConntrack);
  $("#btn-ct-flush").addEventListener("click", async () => {
    if (!confirm("确认清空连接表？")) return;
    await api("/api/conntrack/flush", { method: "POST" });
    toast("已清空"); loadFirewall();
  });

  $("#btn-shell-reload").addEventListener("click", () => ensureShell(true));

  // system
  $$("[data-log-src]").forEach((b) => b.addEventListener("click", () => loadLogs(b.dataset.logSrc)));
  $("#btn-change-pw").addEventListener("click", async () => {
    const r = await post("/api/system/password", { password: $("#new-pw").value });
    toast(r.ok ? "已更新" : r.error, !r.ok);
    if (r.ok) $("#new-pw").value = "";
  });
  $("#btn-reboot").addEventListener("click", async () => {
    if (!confirm("确认重启设备？")) return;
    await api("/api/system/reboot", { method: "POST" });
    toast("正在重启...");
  });
}

async function initApp() {
  switchTab("dashboard");
  clearInterval(pollTimer);
  pollTimer = setInterval(refreshTelemetry, 1000);
  // a LAN address change is waiting for confirmation from this (new) address
  try {
    const n = await api("/api/network");
    if (n.lan_rollback_pending > 0 && confirm(`新的网络设置（LAN 地址 / 网口角色）已生效，确认保留吗？（${n.lan_rollback_pending} 秒后自动恢复原设置）`)) {
      const r = await post("/api/network", { action: "confirm_lan" });
      toast(r.ok ? "新设置已确认保留" : r.error, !r.ok);
    }
  } catch (e) { /* not logged in yet */ }
}

window.addEventListener("DOMContentLoaded", async () => {
  let theme = "light";
  try { theme = localStorage.getItem("mt_theme") || "light"; } catch (e) { /* private mode */ }
  applyTheme(theme);
  bindEvents();
  const st = await (await fetch("/api/auth/status", { credentials: "same-origin" })).json();
  if (!st.authenticated && st.auth_required) {
    $("#login-overlay").classList.remove("hidden");
  } else {
    initApp();
  }
});
