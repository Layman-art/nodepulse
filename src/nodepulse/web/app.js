/* NodePulse — vanilla JS, no build step, no external dependencies.
   All server-supplied values are rendered via textContent (never innerHTML). */
"use strict";

const TOKEN = document.body.dataset.token;
const HIST = 300;
const $ = (s, r = document) => r.querySelector(s);

function cssVar(name) {
  return getComputedStyle(document.documentElement).getPropertyValue(name).trim();
}

const COLORS = {
  gpu: cssVar("--ch-gpu"),
  vram: cssVar("--ch-vram"),
  cpu: cssVar("--ch-cpu"),
  mem: cssVar("--ch-mem"),
  grid: cssVar("--chart-grid"),
  axis: cssVar("--chart-axis"),
  text: cssVar("--text"),
  text2: cssVar("--text-2"),
  text3: cssVar("--text-3"),
  font: cssVar("--f-ui"),
};

function h(tag, props = {}, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(props)) {
    if (v == null) continue;
    if (k === "class") el.className = v;
    else if (k === "text") el.textContent = v;
    else if (k.startsWith("data-") || k.startsWith("aria-")) el.setAttribute(k, v);
    else el[k] = v;
  }
  for (const k of kids) {
    if (k != null && k !== false) el.append(k instanceof Node ? k : document.createTextNode(String(k)));
  }
  return el;
}

// ───────────────────────────────────────────────────────────── formatting
const GiB = 1024 ** 3;
const MiB = 1024 ** 2;

function fmtGB(bytes, digits = 1) {
  if (bytes == null) return "–";
  const g = bytes / GiB;
  return g >= 100 ? g.toFixed(0) : g.toFixed(digits);
}

function fmtBytes(bytes) {
  if (bytes == null) return "–";
  if (bytes >= GiB) return `${fmtGB(bytes, 1)} GB`;
  return `${Math.round(bytes / MiB)} MB`;
}

function fmtRate(bps) {
  if (bps == null) return "–";
  if (bps >= 1e6) return `${(bps / 1e6).toFixed(1)} MB/s`;
  if (bps >= 1e3) return `${(bps / 1e3).toFixed(0)} KB/s`;
  return `${Math.round(bps)} B/s`;
}

function fmtCompactRate(bps) {
  if (bps == null) return "–";
  if (bps >= 1e6) return `${(bps / 1e6).toFixed(1)}M`;
  if (bps >= 1e3) return `${(bps / 1e3).toFixed(0)}K`;
  return `${Math.round(bps)}B`;
}

function fmtNum(n, d = 0) {
  return n == null || Number.isNaN(n) ? "–" : Number(n).toFixed(d);
}

function fmtDurationZh(sec) {
  sec = Math.max(0, Math.floor(sec));
  if (sec < 60) return `${sec} 秒`;
  const m = Math.floor(sec / 60);
  if (m < 60) return `${m} 分钟`;
  const hr = Math.floor(m / 60);
  if (hr < 24) {
    const rm = m % 60;
    return rm ? `${hr} 小时 ${rm} 分` : `${hr} 小时`;
  }
  const d = Math.floor(hr / 24);
  const rh = hr % 24;
  return rh ? `${d} 天 ${rh} 小时` : `${d} 天`;
}

function fmtAgoZh(sec) {
  sec = Math.max(0, sec);
  if (sec < 10) return "刚刚";
  if (sec < 60) return `${Math.round(sec)} 秒前`;
  if (sec < 3600) return `${Math.round(sec / 60)} 分钟前`;
  if (sec < 86400) return `${Math.round(sec / 3600)} 小时前`;
  return `${Math.round(sec / 86400)} 天前`;
}

function hhmmss(ts) {
  return new Date(ts * 1000).toLocaleTimeString("en-GB", { hour12: false });
}

function shortGpu(name) {
  return (name || "GPU")
    .replace(/^NVIDIA\s+(GeForce\s+)?/i, "")
    .replace(/\s+Laptop\s+GPU$/i, " Laptop");
}

function shortCpu(name) {
  if (!name) return "–";
  return name
    .replace(/\(R\)|\(TM\)/g, "")
    .replace(/^Intel\s+/i, "")
    .replace(/^AMD\s+/i, "")
    .replace(/\s+Processor$/i, "")
    .replace(/\s+/g, " ")
    .trim();
}

function shortOs(os) {
  if (!os) return "–";
  const wsl = /WSL/i.test(os);
  let s = os.replace(/\s*\([^)]*\)\s*/g, "").trim();
  s = s.replace(/\s+10\.0\.\d+$/, "");
  s = s.replace(/\s+LTS$/i, "");
  s = s.replace(/^(Ubuntu\s+\d+\.\d+)\.\d+/i, "$1");
  if (wsl && !/WSL/i.test(s)) s += " WSL";
  return s;
}

function shortProc(name) {
  return (name || "proc").replace(/\.exe$/i, "");
}

const NODE_STATUS_ZH = {
  up: "在线",
  connecting: "连接中",
  down: "离线",
  idle: "等待中",
  disabled: "已停用",
};

const JOB_STATUS_ZH = {
  running: "运行中",
  done: "已完成",
  failed: "失败",
  killed: "已终止",
  lost: "失联",
  pending: "等待中",
};

function utilLevelClass(pct) {
  if (pct >= 85) return "lvl-hot";
  if (pct >= 55) return "lvl-warn";
  return "";
}

function barLevelClass(pct) {
  if (pct >= 75) return "lvl-high";
  if (pct >= 40) return "lvl-mid";
  return "";
}

function gpuVramPct(g, hostMemTotal) {
  if (!g.unified && g.mem_total) return (100 * (g.mem_used || 0)) / g.mem_total;
  if (g.unified && hostMemTotal && g.mem_used != null) return (100 * g.mem_used) / hostMemTotal;
  return null;
}

function isGpuIdle(g, hostMemTotal) {
  const util = g.util ?? 0;
  const vpct = gpuVramPct(g, hostMemTotal) ?? 0;
  return util < 15 && vpct < 25 && !(g.procs && g.procs.length);
}

function computeAvailPill(hd, latest) {
  if (hd.status === "down") return { text: "离线", cls: "is-danger" };
  if (hd.status === "connecting") return { text: "连接中", cls: "is-warn" };
  if (hd.status === "disabled") return { text: "已停用", cls: "is-muted" };
  if (hd.status !== "up") return { text: "等待中", cls: "is-muted" };

  const gpus = latest?.gpus || [];
  const hostMemTotal = latest?.mem?.total || hd.facts?.mem_total || 0;
  if (!gpus.length) {
    const cpu = latest?.cpu?.total ?? 0;
    return cpu >= 75 ? { text: "CPU 高负载", cls: "is-warn" } : { text: "CPU 空闲", cls: "is-ok" };
  }
  if (gpus.length === 1 && gpus[0].unified) {
    return (gpus[0].util ?? 0) >= 20
      ? { text: "计算中", cls: "is-sky" }
      : { text: "实时待命", cls: "is-ok" };
  }
  let idle = 0;
  let full = 0;
  for (const g of gpus) {
    const vpct = gpuVramPct(g, hostMemTotal) ?? 0;
    if (isGpuIdle(g, hostMemTotal)) idle++;
    else if ((g.util ?? 0) >= 85 || vpct >= 80) full++;
  }
  const busy = gpus.length - idle;
  if (idle === gpus.length) {
    return { text: gpus.length > 1 ? `${gpus.length}卡空闲` : "GPU 空闲", cls: "is-ok" };
  }
  if (idle > 0) {
    return { text: `${idle}空 · ${busy}忙`, cls: "is-warn" };
  }
  if (full > 0) {
    return { text: gpus.length > 1 ? `${full}满卡` : "满载运行", cls: "is-danger" };
  }
  return { text: gpus.length > 1 ? `${busy}卡运行` : "运行中", cls: "is-warn" };
}

function gpuTileBadge(g, vpct) {
  const procs = (g.procs || []).slice().sort((a, b) => (b.mem || 0) - (a.mem || 0));
  if (procs.length) {
    const name = shortProc(procs[0].name);
    const label = procs.length > 1 ? `${name} +${procs.length - 1}` : name;
    return { text: label, cls: "is-proc", title: procs.map((p) => `${p.name} (PID ${p.pid})`).join("\n") };
  }
  if (g.unified) {
    return (g.util ?? 0) >= 20
      ? { text: "计算中", cls: "is-active", title: "" }
      : { text: "实时待命", cls: "is-idle", title: "" };
  }
  if ((g.util ?? 0) >= 15 || (vpct ?? 0) >= 25) {
    return { text: "使用中", cls: "is-active", title: "" };
  }
  return { text: "空闲", cls: "is-idle", title: "" };
}

function safeThreadsHint(threads, override) {
  if (override && override > 0) return `上限 ${override} 线程`;
  if (!threads) return "自动预留系统核心";
  const cap = threads <= 2 ? 1 : threads <= 4 ? threads - 1 : Math.max(2, Math.min(threads - 2, Math.floor(threads * 0.75)));
  return `自动上限 ${cap} / ${threads} 线程`;
}

// ───────────────────────────────────────────────────────────── app state
const S = {
  nodes: new Map(),
  jobs: new Map(),
  demo: false,
  interval: 1,
  view: "overview",
  detailNode: null,
  detailHoverX: null,
  detailCoreGeom: null,
  selJob: null,
  logOffset: 0,
  logTimer: null,
  ws: null,
  slurm: {
    configured: false,
    config: null,
    platform: { connection: "unconfigured", updated_at: null, error: null },
    instances: [],
    cluster: { nodes: [], partitions: [], updated_at: null, error: null },
  },
  slurmSubView: "resources",
  slurmSortDesc: true,
  slurmSelInst: null,
  slurmEditingNote: false,
  slurmConnCache: new Map(),
  slurmRequestId: null,
};

const SLURM_TERMINAL = new Set([
  "COMPLETED",
  "CANCELLED",
  "FAILED",
  "TIMEOUT",
  "NODE_FAIL",
  "OUT_OF_MEMORY",
  "PREEMPTED",
  "BOOT_FAIL",
]);

const SLURM_STATE_ZH = {
  PENDING: "排队中",
  CONFIGURING: "准备中",
  RUNNING: "运行中",
  COMPLETING: "收尾中",
  COMPLETED: "已结束",
  CANCELLED: "已取消",
  FAILED: "失败",
  TIMEOUT: "已超时",
  NODE_FAIL: "节点故障",
  OUT_OF_MEMORY: "内存超限",
  PREEMPTED: "已抢占",
  BOOT_FAIL: "启动失败",
  AWAITING_ACCOUNTING: "核对终态中",
  IDENTITY_MISMATCH: "身份异常",
};

let toastTimer = null;
function showToast(msg) {
  const el = $("#toast");
  if (!el) return;
  el.textContent = msg;
  el.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => {
    el.hidden = true;
  }, 2600);
}

function makeUuid() {
  if (globalThis.crypto && typeof crypto.randomUUID === "function") return crypto.randomUUID();
  return "xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx".replace(/[xy]/g, (c) => {
    const r = (Math.random() * 16) | 0;
    return (c === "x" ? r : (r & 0x3) | 0x8).toString(16);
  });
}

function fmtIsoTime(iso) {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return String(iso);
  return d.toLocaleString("zh-CN", {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  });
}

function isSlurmActive(inst) {
  return !SLURM_TERMINAL.has(inst?.scheduler?.state);
}

function slurmStatusLabel(inst) {
  if (!inst) return "—";
  if (inst.submission === "submitting") return "提交中";
  if (inst.submission === "uncertain" && !inst.job_id) return "待核对";
  const st = inst.scheduler?.state;
  if (!st) return "等待调度";
  return SLURM_STATE_ZH[st] || st;
}

function slurmStatusClass(inst) {
  const st = inst?.scheduler?.state;
  if (st === "RUNNING") return "st-running";
  if (st === "COMPLETED") return "st-done";
  if (
    st === "FAILED" ||
    st === "NODE_FAIL" ||
    st === "OUT_OF_MEMORY" ||
    st === "BOOT_FAIL" ||
    st === "IDENTITY_MISMATCH" ||
    (inst?.submission === "uncertain" && !inst?.job_id)
  ) {
    return "st-failed";
  }
  return "st-pending";
}

// ───────────────────────────────────────────────────────────── GPU & CPU/Mem tile components
function makeGpuTileDom() {
  const label = h("span", { class: "gpu-label" });
  const util = h("span", { class: "gpu-util", text: "–" });
  const barFill = h("div", { class: "bar-fill" });
  const memK = h("span", { class: "gpu-mem-k" });
  const memV = h("span", { class: "gpu-mem-v" });
  const meta = h("span", { class: "gpu-meta" });
  const badge = h("span", { class: "tile-badge" });

  const root = h(
    "div",
    { class: "gpu-tile" },
    h("div", { class: "gpu-top" }, label, util),
    h("div", { class: "bar-track" }, barFill),
    h("div", { class: "gpu-mem" }, memK, memV),
    h("div", { class: "gpu-bottom" }, meta, badge),
  );
  return { root, label, util, barFill, memK, memV, meta, badge };
}

function updateGpuTileDom(dom, g, opts) {
  const { single, hostMemTotal, agpuCores } = opts;
  const u = g.util ?? 0;
  const vpct = gpuVramPct(g, hostMemTotal);
  const barPct = vpct != null ? vpct : u;
  const isHot = (g.temp ?? 0) >= 82 || u >= 88;
  const isBusy = !isHot && (u >= 50 || (vpct ?? 0) >= 65);

  dom.root.className = `gpu-tile${isHot ? " is-hot" : isBusy ? " is-busy" : ""}`;
  const model = shortGpu(g.name);
  if (g.unified) {
    dom.label.textContent = model.includes("GPU") ? model : `${model} · GPU`;
  } else if (single) {
    dom.label.textContent = `${model} · GPU ${g.index}`;
  } else {
    dom.label.textContent = `GPU ${g.index}`;
  }
  dom.label.title = g.name || "";

  dom.util.textContent = g.util != null ? `${fmtNum(g.util)}%` : "–";
  dom.util.className = `gpu-util ${utilLevelClass(u)}`;

  dom.barFill.style.width = `${Math.max(0, Math.min(100, barPct)).toFixed(1)}%`;
  dom.barFill.className = `bar-fill ${barLevelClass(barPct)}`;

  if (g.unified) {
    dom.memK.textContent = vpct != null ? `统一内存 ${Math.round(vpct)}%` : "统一内存";
    dom.memV.textContent = hostMemTotal
      ? `${fmtBytes(g.mem_used)} / ${fmtGB(hostMemTotal, 0)} GB`
      : fmtBytes(g.mem_used);
  } else if (g.mem_total) {
    dom.memK.textContent = `显存 ${Math.round(vpct ?? 0)}%`;
    dom.memV.textContent = `${fmtGB(g.mem_used, 1)} / ${fmtGB(g.mem_total, 0)} G`;
  } else {
    dom.memK.textContent = "显存";
    dom.memV.textContent = "–";
  }

  const parts = [];
  if (g.temp != null) parts.push(`${fmtNum(g.temp)}°C`);
  if (g.power != null) parts.push(`${fmtNum(g.power)}W`);
  if (!parts.length) {
    if (g.unified) parts.push(agpuCores ? `${agpuCores} 核 GPU` : "Apple Silicon");
    else parts.push(model);
  }
  dom.meta.textContent = parts.join(" · ");
  dom.meta.className = `gpu-meta${(g.temp ?? 0) >= 82 ? " is-hot-temp" : ""}`;

  const b = gpuTileBadge(g, vpct);
  dom.badge.textContent = b.text;
  dom.badge.className = `tile-badge ${b.cls}`;
  dom.badge.title = b.title || "";
}

// Prominent CPU + Memory dual progress bar strip (for multi-GPU cards)
function makeSysStripDom() {
  const cpuPct = h("b", { text: "–" });
  const cpuSub = h("span", { class: "sys-meter-v", text: "–" });
  const cpuBar = h("div", { class: "bar-fill bar-cpu" });

  const memPct = h("b", { text: "–" });
  const memSub = h("span", { class: "sys-meter-v", text: "–" });
  const memBar = h("div", { class: "bar-fill bar-mem" });

  const root = h(
    "div",
    { class: "sys-strip" },
    h(
      "div",
      { class: "sys-meter" },
      h("div", { class: "sys-meter-head" }, h("span", { class: "sys-meter-k" }, "CPU", cpuPct), cpuSub),
      h("div", { class: "bar-track bar-track-sm" }, cpuBar),
    ),
    h(
      "div",
      { class: "sys-meter" },
      h("div", { class: "sys-meter-head" }, h("span", { class: "sys-meter-k" }, "内存", memPct), memSub),
      h("div", { class: "bar-track bar-track-sm" }, memBar),
    ),
  );
  return { root, cpuPct, cpuSub, cpuBar, memPct, memSub, memBar };
}

function updateSysStripDom(dom, hd, latest) {
  const f = hd.facts || {};
  const cpu = latest?.cpu?.total;
  const threads = f.threads || latest?.cpu?.cores?.length;
  dom.cpuPct.textContent = cpu != null ? `${fmtNum(cpu)}%` : "–";
  dom.cpuSub.textContent = threads ? `${threads}核${latest?.load ? ` · 负载 ${fmtNum(latest.load[0], 1)}` : ""}` : "–";
  dom.cpuBar.style.width = `${Math.max(0, Math.min(100, cpu ?? 0)).toFixed(1)}%`;
  dom.cpuBar.className = `bar-fill bar-cpu ${barLevelClass(cpu ?? 0)}`;

  const m = latest?.mem;
  if (m && m.total) {
    const mp = (100 * m.used) / m.total;
    const free = Math.max(0, m.total - m.used);
    dom.memPct.textContent = `${Math.round(mp)}%`;
    dom.memSub.textContent = `${fmtGB(m.used, 1)} / ${fmtGB(m.total, 0)} GB · 剩 ${fmtGB(free, free >= 10 * GiB ? 0 : 1)}G`;
    dom.memBar.style.width = `${Math.max(0, Math.min(100, mp)).toFixed(1)}%`;
    dom.memBar.className = `bar-fill bar-mem ${barLevelClass(mp)}`;
  } else {
    dom.memPct.textContent = "–";
    dom.memSub.textContent = f.mem_total ? fmtBytes(f.mem_total) : "–";
    dom.memBar.style.width = "0%";
  }
}

// Right panel for single-GPU / Mac / CPU-only cards: CPU + Memory progress bars + compact specs
function makeRightPanelDom(showCpuBar = true) {
  const cpuPct = h("b", { text: "–" });
  const cpuSub = h("span", { class: "mini-meter-sub", text: "–" });
  const cpuBar = h("div", { class: "bar-fill bar-cpu" });

  const memPct = h("b", { text: "–" });
  const memSub = h("span", { class: "mini-meter-sub", text: "–" });
  const memBar = h("div", { class: "bar-fill bar-mem" });

  const barsRow = h("div", { class: "mini-bars" });
  if (showCpuBar) {
    barsRow.append(
      h(
        "div",
        { class: "mini-meter" },
        h("div", { class: "mini-meter-head" }, h("span", { class: "mini-meter-k" }, "CPU", cpuPct), cpuSub),
        h("div", { class: "bar-track bar-track-sm" }, cpuBar),
      ),
    );
  }
  barsRow.append(
    h(
      "div",
      { class: "mini-meter", style: showCpuBar ? "" : "grid-column: 1 / -1" },
      h("div", { class: "mini-meter-head" }, h("span", { class: "mini-meter-k" }, "内存", memPct), memSub),
      h("div", { class: "bar-track bar-track-sm" }, memBar),
    ),
  );

  const fields = ["model", "os", "net", "rtt"];
  const labels = { model: "型号", os: "系统", net: "网络", rtt: "延迟" };
  const map = {};
  const specs = h("div", { class: "spec-matrix" });
  for (const k of fields) {
    const val = h("span", { class: "spec-v", text: "–" });
    map[k] = val;
    specs.append(h("div", { class: "spec-item" }, h("span", { class: "spec-k", text: labels[k] }), val));
  }

  const root = h("div", { class: "right-panel" }, barsRow, specs);
  return { root, cpuPct, cpuSub, cpuBar, memPct, memSub, memBar, map, showCpuBar };
}

function updateRightPanelDom(rp, hd, latest) {
  const f = hd.facts || {};
  const cpu = latest?.cpu?.total;
  const threads = f.threads || latest?.cpu?.cores?.length;
  if (rp.showCpuBar) {
    rp.cpuPct.textContent = cpu != null ? `${fmtNum(cpu)}%` : "–";
    rp.cpuSub.textContent = threads ? `${threads}核` : "–";
    rp.cpuBar.style.width = `${Math.max(0, Math.min(100, cpu ?? 0)).toFixed(1)}%`;
    rp.cpuBar.className = `bar-fill bar-cpu ${barLevelClass(cpu ?? 0)}`;
  }

  const m = latest?.mem;
  if (m && m.total) {
    const mp = (100 * m.used) / m.total;
    rp.memPct.textContent = `${Math.round(mp)}%`;
    rp.memSub.textContent = `${fmtGB(m.used, 1)}/${fmtGB(m.total, 0)}G`;
    rp.memBar.style.width = `${Math.max(0, Math.min(100, mp)).toFixed(1)}%`;
    rp.memBar.className = `bar-fill bar-mem ${barLevelClass(mp)}`;
  } else {
    rp.memPct.textContent = "–";
    rp.memSub.textContent = f.mem_total ? fmtBytes(f.mem_total) : "–";
    rp.memBar.style.width = "0%";
  }

  const cpuModel = shortCpu(f.cpu);
  rp.map.model.textContent = cpuModel;
  rp.map.model.title = f.cpu || "";

  const osTxt = shortOs(f.os || hd.os);
  rp.map.os.textContent = osTxt;
  rp.map.os.title = f.os || hd.os || "";

  const net = latest?.net;
  rp.map.net.textContent = net ? `↓${fmtCompactRate(net.rx)} ↑${fmtCompactRate(net.tx)}` : "–";
  rp.map.net.title = net ? `下载 ${fmtRate(net.rx)} / 上传 ${fmtRate(net.tx)}` : "";

  if (hd.kind === "local") {
    rp.map.rtt.textContent = "本机直连";
  } else if (hd.rtt_ms != null) {
    rp.map.rtt.textContent = `${fmtNum(hd.rtt_ms, 1)} ms`;
  } else {
    rp.map.rtt.textContent = "–";
  }
}

// ───────────────────────────────────────────────────────────── NodeCard
class NodeCard {
  constructor(header) {
    this.el = $("#tpl-node").content.firstElementChild.cloneNode(true);
    this.hist = [];
    this.latest = null;
    this.mode = null;
    this.parts = null;
    this.dirty = false;

    const q = (s) => this.el.querySelector(s);
    this.r = {
      title: q(".node-title"),
      tags: q(".node-tags"),
      avail: q(".avail-pill"),
      reconnect: q(".card-reconnect"),
      body: q(".card-body"),
      fCpu: q(".f-cpu b"),
      fMem: q(".f-mem b"),
      fFree: q(".f-free"),
      detailBtn: q(".card-detail"),
    };

    this.el.addEventListener("click", () => openDetail(this.h.name));
    this.el.addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") {
        e.preventDefault();
        openDetail(this.h.name);
      }
    });
    this.r.detailBtn.addEventListener("click", (e) => {
      e.stopPropagation();
      openDetail(this.h.name);
    });
    this.r.reconnect.addEventListener("click", (e) => {
      e.stopPropagation();
      api(`/api/nodes/${encodeURIComponent(this.h.name)}/reconnect`, { method: "POST" }).catch(() => {});
    });

    this.setHeader(header);
  }

  setHeader(hd) {
    this.h = hd;
    this.el.dataset.status = hd.status;
    this.r.title.textContent = hd.name;
    this.r.title.title = hd.slurm?.name ? `${hd.name} · ${hd.slurm.name}` : hd.name;

    const chips = [];
    if (hd.kind === "local") chips.push({ text: "本机", cls: "tag-chip" });
    else if (hd.kind === "demo") chips.push({ text: "演示", cls: "tag-chip" });
    else if (hd.slurm_instance) chips.push({ text: "Slurm", cls: "tag-chip is-slurm" });
    for (const t of hd.tags || []) {
      if (hd.slurm_instance && t.toLowerCase() === "slurm") continue;
      if (chips.length < 3 && !chips.some((c) => c.text === t)) {
        chips.push({ text: t, cls: "tag-chip" });
      }
    }
    if (hd.slurm?.time_left && hd.slurm.time_left !== "UNLIMITED" && chips.length < 3) {
      chips.push({ text: `剩 ${hd.slurm.time_left}`, cls: "tag-chip" });
    }
    this.r.tags.replaceChildren(...chips.map((c) => h("span", { class: c.cls, text: c.text })));

    this.r.reconnect.hidden = hd.status !== "down";
    this.dirty = true;
  }

  addSnap(s, rtt) {
    this.hist.push(s);
    if (this.hist.length > HIST) this.hist.splice(0, this.hist.length - HIST);
    this.latest = s;
    if (rtt != null) this.h.rtt_ms = rtt;
    this.dirty = true;
  }

  ensureMode(mode, gpuCount = 0) {
    if (this.mode === mode) return;
    this.mode = mode;
    this.r.body.replaceChildren();

    if (mode === "placeholder") {
      const msg = h("span", { class: "node-placeholder-msg" });
      this.r.body.append(h("div", { class: "node-placeholder" }, msg));
      this.parts = { msg };
    } else if (mode.startsWith("multi:")) {
      const grid = h("div", { class: "gpu-grid" });
      const tiles = [];
      for (let i = 0; i < gpuCount; i++) {
        const t = makeGpuTileDom();
        tiles.push(t);
        grid.append(t.root);
      }
      const sys = makeSysStripDom();
      this.r.body.append(grid, sys.root);
      this.parts = { tiles, sys };
    } else if (mode === "single") {
      const tile = makeGpuTileDom();
      const right = makeRightPanelDom(true);
      this.r.body.append(h("div", { class: "split-panel" }, tile.root, right.root));
      this.parts = { tile, right };
    } else if (mode === "cpu-only") {
      const tile = makeGpuTileDom();
      const right = makeRightPanelDom(false);
      this.r.body.append(h("div", { class: "split-panel" }, tile.root, right.root));
      this.parts = { tile, right };
    }
  }

  render() {
    this.dirty = false;
    const hd = this.h;
    const L = this.latest;

    const pill = computeAvailPill(hd, L);
    this.r.avail.textContent = pill.text;
    this.r.avail.className = `avail-pill ${pill.cls}`;

    if (hd.status !== "up" && !L) {
      this.ensureMode("placeholder");
      this.parts.msg.textContent =
        hd.status === "down"
          ? hd.error || "连接已断开，请检查网络或 SSH 配置"
          : hd.status === "connecting"
            ? "正在建立 SSH 连接并启动实时采样..."
            : hd.status === "disabled"
              ? "该节点已停用"
              : "等待连接中...";
    } else {
      const gpus = L?.gpus || [];
      const hostMemTotal = L?.mem?.total || hd.facts?.mem_total || 0;
      if (gpus.length >= 2) {
        this.ensureMode(`multi:${gpus.length}`, gpus.length);
        gpus.forEach((g, i) => {
          updateGpuTileDom(this.parts.tiles[i], g, {
            single: false,
            hostMemTotal,
            agpuCores: hd.facts?.agpu_cores,
          });
        });
        updateSysStripDom(this.parts.sys, hd, L);
      } else if (gpus.length === 1) {
        this.ensureMode("single");
        updateGpuTileDom(this.parts.tile, gpus[0], {
          single: true,
          hostMemTotal,
          agpuCores: hd.facts?.agpu_cores,
        });
        updateRightPanelDom(this.parts.right, hd, L);
      } else {
        this.ensureMode("cpu-only");
        const cpu = L?.cpu?.total;
        const threads = hd.facts?.threads || L?.cpu?.cores?.length;
        const t = this.parts.tile;
        const u = cpu ?? 0;
        t.root.className = `gpu-tile${u >= 88 ? " is-hot" : u >= 60 ? " is-busy" : ""}`;
        t.label.textContent = "CPU 处理器";
        t.util.textContent = cpu != null ? `${fmtNum(cpu)}%` : "–";
        t.util.className = `gpu-util ${utilLevelClass(u)}`;
        t.barFill.style.width = `${Math.max(0, Math.min(100, u)).toFixed(1)}%`;
        t.barFill.className = `bar-fill bar-cpu ${barLevelClass(u)}`;
        t.memK.textContent = threads ? `${threads} 线程` : "处理器";
        t.memV.textContent = L?.load ? `负载 ${fmtNum(L.load[0], 2)}` : "无独立 GPU";
        t.meta.textContent = hd.address;
        t.meta.className = "gpu-meta";
        t.badge.textContent = u >= 75 ? "高负载" : u >= 25 ? "运行中" : "空闲";
        t.badge.className = `tile-badge ${u >= 25 ? "is-active" : "is-idle"}`;
        updateRightPanelDom(this.parts.right, hd, L);
      }
    }

    const cpu = L?.cpu?.total;
    this.r.fCpu.textContent = cpu != null ? `${fmtNum(cpu)}%` : "–";
    const m = L?.mem;
    if (m && m.total) {
      const mpct = Math.round((100 * m.used) / m.total);
      const free = Math.max(0, m.total - m.used);
      this.r.fMem.textContent = `${mpct}%`;
      this.r.fFree.textContent = `/ 剩 ${fmtGB(free, free >= 10 * GiB ? 0 : 1)} GB`;
      this.r.fFree.hidden = false;
    } else {
      this.r.fMem.textContent = "–";
      this.r.fFree.hidden = true;
    }
  }
}

// ───────────────────────────────────────────────────────────── rack & fleet totals
function upsertNode(header, history) {
  let card = S.nodes.get(header.name);
  if (!card) {
    card = new NodeCard(header);
    S.nodes.set(header.name, card);
    $("#rack").append(card.el);
  } else {
    card.setHeader({ ...card.h, ...header });
  }
  if (history) {
    card.hist = history.slice(-HIST);
    card.latest = card.hist[card.hist.length - 1] || header.latest || null;
  }
  card.render();
  refreshJumpSelect();
  renderEmptyHint();
  if (S.detailNode === header.name) renderDetailDrawer();
}

function renderEmptyHint() {
  const realRemote = [...S.nodes.values()].filter((n) => n.h.kind !== "local");
  $("#empty-rack").hidden = realRemote.length > 0 || S.demo;
}

function renderTotals() {
  let up = 0;
  let total = 0;
  let gpus = 0;
  let vu = 0;
  let vt = 0;
  let pw = 0;
  let hasPw = false;
  let threads = 0;
  let busyThreads = 0;

  for (const c of S.nodes.values()) {
    if (c.h.status === "disabled") continue;
    total++;
    if (c.h.status !== "up") continue;
    up++;
    const L = c.latest;
    const t = c.h.facts?.threads || L?.cpu?.cores?.length || 0;
    if (t > 0) {
      threads += t;
      if (L?.cpu?.total != null) busyThreads += (L.cpu.total / 100) * t;
    }
    for (const g of L?.gpus || []) {
      if (g.unified) continue;
      gpus++;
      vu += g.mem_used || 0;
      vt += g.mem_total || 0;
      if (g.power != null) {
        pw += g.power;
        hasPw = true;
      }
    }
  }

  $("#t-nodes").replaceChildren(`${up}`, h("small", { text: `/${total}` }));
  $("#t-gpus").textContent = `${gpus}`;
  $("#fp-gpus").hidden = gpus === 0;

  if (vt > 0) {
    $("#fp-vram").hidden = false;
    $("#t-vram").replaceChildren(`${fmtGB(vu, 1)}`, h("small", { text: `/ ${fmtGB(vt, 0)} GB` }));
  } else {
    $("#fp-vram").hidden = true;
  }

  if (threads > 0) {
    $("#fp-cpu").hidden = false;
    $("#t-cpu").replaceChildren(`${Math.round((100 * busyThreads) / threads)}%`, h("small", { text: `/ ${threads}核` }));
  } else {
    $("#fp-cpu").hidden = true;
  }

  if (hasPw) {
    $("#fp-power").hidden = false;
    $("#t-power").replaceChildren(`${Math.round(pw)}`, h("small", { text: "W" }));
  } else {
    $("#fp-power").hidden = true;
  }
}

// ───────────────────────────────────────────────────────────── views & navigation
function setView(name) {
  S.view = name;
  $("#view-overview").hidden = name !== "overview";
  $("#view-cluster").hidden = name !== "cluster";
  $("#view-jobs").hidden = name !== "jobs";
  for (const btn of document.querySelectorAll(".topbar .nav-tab")) {
    const active = btn.dataset.view === name;
    btn.classList.toggle("is-active", active);
    btn.setAttribute("aria-selected", String(active));
  }
  if (name === "jobs" && !S.selJob && S.jobs.size) {
    const all = [...S.jobs.values()].sort((a, b) => b.created - a.created);
    const activeJob = all.find((j) => j.status === "running" || j.status === "pending") || all[0];
    if (activeJob) selectJob(activeJob.id);
  }
  if (name === "cluster") {
    renderSlurm();
  }
}

for (const btn of document.querySelectorAll(".topbar .nav-tab")) {
  btn.addEventListener("click", () => setView(btn.dataset.view));
}

$("#empty-cluster-btn").addEventListener("click", () => setView("cluster"));

// ───────────────────────────────────────────────────────────── Device Detail Drawer
function openDetail(name) {
  if (!S.nodes.has(name)) return;
  S.detailNode = name;
  S.detailHoverX = null;
  $("#detail-overlay").hidden = false;
  renderDetailDrawer();
  drawDetailScope();
  drawDetailCores();
}

function closeOverlays() {
  $("#detail-overlay").hidden = true;
  $("#wire-overlay").hidden = true;
  $("#add-overlay").hidden = true;
  $("#slurm-create-overlay").hidden = true;
  $("#slurm-config-overlay").hidden = true;
  S.detailNode = null;
}

$("#detail-close").addEventListener("click", closeOverlays);
$("#wire-close").addEventListener("click", closeOverlays);
$("#add-close").addEventListener("click", closeOverlays);
$("#add-cancel").addEventListener("click", closeOverlays);
$("#sc-close").addEventListener("click", closeOverlays);
$("#sc-cancel").addEventListener("click", closeOverlays);
$("#sconf-close").addEventListener("click", closeOverlays);
$("#sconf-cancel").addEventListener("click", closeOverlays);

for (const ov of [
  "#detail-overlay",
  "#wire-overlay",
  "#add-overlay",
  "#slurm-create-overlay",
  "#slurm-config-overlay",
]) {
  $(ov).addEventListener("click", (e) => {
    if (e.target === $(ov)) closeOverlays();
  });
}

document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") closeOverlays();
});

$("#btn-wire").addEventListener("click", () => {
  closeOverlays();
  $("#wire-overlay").hidden = false;
  const list = $("#wire");
  list.scrollTop = list.scrollHeight;
});

function openAddModal() {
  closeOverlays();
  refreshJumpSelect();
  $("#a-result").hidden = true;
  $("#add-overlay").hidden = false;
  $("#a-name").focus();
}

$("#btn-add-node").addEventListener("click", openAddModal);
$("#empty-add-btn").addEventListener("click", openAddModal);

$("#d-reconnect").addEventListener("click", () => {
  if (!S.detailNode) return;
  api(`/api/nodes/${encodeURIComponent(S.detailNode)}/reconnect`, { method: "POST" }).catch(() => {});
});

$("#d-remove").addEventListener("click", async () => {
  const name = S.detailNode;
  if (!name) return;
  if (!confirm(`确定要移除设备「${name}」吗？\n这只会将其从本地清单移除，不会影响设备上的文件或已运行任务。`)) return;
  try {
    await api(`/api/nodes/${encodeURIComponent(name)}`, { method: "DELETE" });
    closeOverlays();
  } catch (e) {
    alert(`移除失败：${e.message}`);
  }
});

$("#d-slurm-ssh").addEventListener("click", async () => {
  const card = S.detailNode ? S.nodes.get(S.detailNode) : null;
  const id = card?.h?.slurm_instance;
  if (!id) return;
  try {
    const info = await api(`/api/slurm/instances/${encodeURIComponent(id)}/connection`);
    await navigator.clipboard.writeText(info.command);
    showToast("SSH 命令已复制到剪贴板");
  } catch (e) {
    alert(`获取 SSH 命令失败：${e.message}`);
  }
});

$("#d-slurm-open").addEventListener("click", () => {
  const card = S.detailNode ? S.nodes.get(S.detailNode) : null;
  const id = card?.h?.slurm_instance;
  closeOverlays();
  if (id) openSlurmInstance(id);
});

$("#d-slurm-destroy").addEventListener("click", async () => {
  const card = S.detailNode ? S.nodes.get(S.detailNode) : null;
  const id = card?.h?.slurm_instance;
  if (!id) return;
  const label = card.h.slurm?.name || card.h.name;
  if (!confirm(`销毁 Slurm 实例「${label}」将执行 scancel 释放资源并结束其中的计算。确定销毁？`)) return;
  try {
    await api(`/api/slurm/instances/${encodeURIComponent(id)}`, { method: "DELETE" });
    showToast("已请求销毁 Slurm 实例");
    closeOverlays();
  } catch (e) {
    alert(`销毁失败：${e.message}`);
  }
});

function detailSeries(card) {
  const out = [];
  const L = card.latest;
  if (!L && !card.hist.length) return out;
  const gpus = L?.gpus || [];
  const multi = gpus.length > 1;
  gpus.forEach((g, i) => {
    out.push({
      key: `g${i}`,
      name: multi ? `GPU ${g.index}` : "GPU",
      color: COLORS.gpu,
      dash: i === 0 ? [] : [5, 3],
      val: (s) => s.gpus?.[i]?.util,
    });
  });
  if (gpus.some((g) => !g.unified && g.mem_total)) {
    out.push({
      key: "vram",
      name: "显存",
      color: COLORS.vram,
      dash: [5, 4],
      val: (s) => {
        const gs = (s.gpus || []).filter((g) => !g.unified && g.mem_total);
        const tot = gs.reduce((a, g) => a + g.mem_total, 0);
        return tot ? (100 * gs.reduce((a, g) => a + g.mem_used, 0)) / tot : null;
      },
    });
  }
  out.push({ key: "cpu", name: "CPU", color: COLORS.cpu, dash: [], val: (s) => s.cpu?.total });
  out.push({
    key: "mem",
    name: "内存",
    color: COLORS.mem,
    dash: [3, 3],
    val: (s) => (s.mem?.total ? (100 * s.mem.used) / s.mem.total : null),
  });
  return out;
}

function renderDetailDrawer() {
  const name = S.detailNode;
  if (!name || $("#detail-overlay").hidden) return;
  const card = S.nodes.get(name);
  if (!card) {
    closeOverlays();
    return;
  }

  const hd = card.h;
  const f = hd.facts || {};
  const L = card.latest;

  $("#d-name").textContent = hd.name;
  $("#d-dot").className = `dot is-${hd.status}`;
  const statusStr = NODE_STATUS_ZH[hd.status] || hd.status;
  const since = Math.max(0, Date.now() / 1000 - hd.since);
  $("#d-sub").textContent = `${statusStr}${hd.status === "up" ? ` · 已运行 ${fmtDurationZh(since)}` : ""} · ${hd.address}`;

  const canReconnect = hd.kind !== "demo";
  const isSlurm = Boolean(hd.slurm_instance);
  const canRemove = hd.kind !== "local" && hd.kind !== "demo" && !isSlurm;
  $("#d-reconnect").hidden = !canReconnect;
  $("#d-slurm-ssh").hidden = !isSlurm;
  $("#d-slurm-open").hidden = !isSlurm;
  $("#d-slurm-destroy").hidden = !isSlurm;
  $("#d-remove").hidden = !canRemove;
  $("#d-actions").hidden = !canReconnect && !canRemove && !isSlurm;

  const ser = detailSeries(card);
  $("#d-legend").replaceChildren(
    ...ser.map((s) =>
      h("span", { class: "legend-item" }, h("i", { class: "legend-swatch", style: `background:${s.color}` }), s.name),
    ),
  );
  const noSig = hd.status !== "up" && !card.hist.length;
  $("#d-nosig").hidden = !noSig;
  if (noSig) {
    $("#d-nosig-title").textContent = hd.status === "down" ? "设备已离线" : "正在连接设备";
    $("#d-nosig-msg").textContent = hd.error || "建立连接后将自动绘制近 5 分钟趋势";
  }

  const gpus = L?.gpus || [];
  const hostMemTotal = L?.mem?.total || f.mem_total || 0;
  const gpuSec = $("#d-gpu-section");
  const gpuBox = $("#d-gpus");
  if (!gpus.length) {
    gpuSec.hidden = true;
  } else {
    gpuSec.hidden = false;
    gpuBox.replaceChildren(
      ...gpus.map((g) => {
        const u = g.util ?? 0;
        const vpct = gpuVramPct(g, hostMemTotal);
        const barPct = vpct != null ? vpct : u;
        const metrics = [];
        if (g.unified) {
          metrics.push(["统一内存", `${fmtBytes(g.mem_used)}${hostMemTotal ? ` / ${fmtGB(hostMemTotal, 0)} GB` : ""}`]);
          if (f.agpu_cores) metrics.push(["核心数", `${f.agpu_cores} 核`]);
        } else {
          metrics.push(["显存", `${fmtGB(g.mem_used, 1)} / ${fmtGB(g.mem_total, 1)} GB (${Math.round(vpct ?? 0)}%)`]);
        }
        if (g.temp != null) metrics.push(["温度", `${fmtNum(g.temp)} °C`]);
        if (g.power != null) {
          metrics.push(["功耗", `${fmtNum(g.power)} W${g.power_limit ? ` / ${fmtNum(g.power_limit)} W` : ""}`]);
        }
        if (g.fan != null) metrics.push(["风扇", `${fmtNum(g.fan)}%`]);
        if (g.clock != null) metrics.push(["频率", `${fmtNum(g.clock)} MHz`]);
        if (g.pstate) metrics.push(["功耗档位", g.pstate]);

        const procs = (g.procs || []).slice().sort((a, b) => (b.mem || 0) - (a.mem || 0));
        const procEl = procs.length
          ? h(
              "div",
              { class: "dgpu-procs" },
              ...procs.map((p) =>
                h(
                  "div",
                  { class: "dgpu-proc-row" },
                  h("span", { text: `${p.name} (PID ${p.pid})` }),
                  h("span", { text: p.mem != null ? fmtBytes(p.mem) : "–" }),
                ),
              ),
            )
          : !g.unified
            ? h("div", { class: "dgpu-procs" }, h("span", { style: "color:var(--text-3)", text: "当前无 GPU 计算进程" }))
            : null;

        return h(
          "div",
          { class: "detail-gpu-card" },
          h(
            "div",
            { class: "dgpu-head" },
            h("span", { class: "dgpu-name", text: g.unified ? g.name : `GPU ${g.index} · ${shortGpu(g.name)}` }),
            h("span", { class: `dgpu-util ${utilLevelClass(u)}`, text: g.util != null ? `${fmtNum(g.util)}%` : "–" }),
          ),
          h(
            "div",
            { class: "bar-track" },
            h("div", {
              class: `bar-fill ${barLevelClass(barPct)}`,
              style: `width:${Math.max(0, Math.min(100, barPct)).toFixed(1)}%`,
            }),
          ),
          h(
            "div",
            { class: "dgpu-metrics" },
            ...metrics.map(([k, v]) => h("div", {}, h("span", { text: k }), h("b", { text: v }))),
          ),
          procEl,
        );
      }),
    );
  }

  const cores = L?.cpu?.cores || [];
  $("#d-cores-section").hidden = cores.length === 0;
  if (cores.length) {
    $("#d-cores-meta").textContent = `${cores.length} 线程 · 总占用 ${fmtNum(L?.cpu?.total)}%`;
  }

  const m = L?.mem;
  const safety = hd.safety || {};
  const specRows = [
    ["操作系统", f.os || hd.os || "尚未识别"],
    ["连接地址", hd.address],
    ["处理器", f.cpu ? `${f.cpu}${f.threads ? ` (${f.threads} 线程)` : ""}` : "–"],
    [
      "内存使用",
      m
        ? `${fmtGB(m.used, 1)} / ${fmtGB(m.total, 1)} GB (剩 ${fmtGB(Math.max(0, m.total - m.used), 1)} GB)`
        : f.mem_total
          ? fmtBytes(f.mem_total)
          : "–",
    ],
    ["实时网络", L?.net ? `下载 ${fmtRate(L.net.rx)} · 上传 ${fmtRate(L.net.tx)}` : "–"],
    ["网络延迟", hd.kind === "local" ? "本机直连" : hd.rtt_ms != null ? `${fmtNum(hd.rtt_ms, 1)} ms` : "–"],
    ["防崩溃 · CPU 保护", `低优先级 · ${safeThreadsHint(f.threads, safety.max_cpu_threads)}`],
    [
      "防崩溃 · 内存/温控",
      `保留 ≥${safety.min_free_ram_gb ?? 2} GB 内存 · GPU 温控 ${safety.max_gpu_temp ?? 90}°C（显卡不限速）`,
    ],
  ];
  if (L?.load) specRows.push(["系统负载", L.load.map((x) => fmtNum(x, 2)).join(" / ")]);
  if (m && m.swap_total) specRows.push(["交换分区", `${fmtBytes(m.swap_used)} / ${fmtBytes(m.swap_total)}`]);
  if (hd.slurm) {
    specRows.push(["Slurm 实例", hd.slurm.name || hd.name]);
    specRows.push(["Slurm 作业 / 分区", `#${hd.slurm.job_id || "—"} · ${hd.slurm.partition || "—"}`]);
    specRows.push([
      "Slurm 申请规格",
      `${hd.slurm.cpus ?? "—"} CPU · ${hd.slurm.gpus ?? 0} GPU · ${hd.slurm.memory || "—"}`,
    ]);
    specRows.push(["Slurm 剩余时间", hd.slurm.time_left || "—"]);
  }
  if (hd.tags && hd.tags.length) specRows.push(["标签", hd.tags.join("、")]);

  $("#d-specs").replaceChildren(
    ...specRows.map(([k, v]) => h("div", { class: "detail-spec-row" }, h("dt", { text: k }), h("dd", { text: v }))),
  );
}

function drawDetailScope() {
  if (!S.detailNode || $("#detail-overlay").hidden) return;
  const card = S.nodes.get(S.detailNode);
  if (!card) return;
  const cv = $("#d-scope");
  const ctx = cv.getContext("2d");
  const W = cv.clientWidth;
  const H = cv.clientHeight;
  const dpr = devicePixelRatio || 1;
  if (!W || !H) return;
  if (cv.width !== Math.round(W * dpr) || cv.height !== Math.round(H * dpr)) {
    cv.width = Math.round(W * dpr);
    cv.height = Math.round(H * dpr);
  }
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, W, H);

  const x0 = 36;
  const x1 = W - 14;
  const y0 = 14;
  const y1 = H - 24;
  const span = HIST * S.interval;
  const now = Date.now() / 1000;
  const X = (t) => x1 - ((now - t) / span) * (x1 - x0);
  const Y = (v) => y1 - (Math.max(0, Math.min(100, v)) / 100) * (y1 - y0);

  ctx.lineWidth = 1;
  for (let j = 0; j <= 4; j++) {
    const y = Math.round(y0 + (j / 4) * (y1 - y0)) + 0.5;
    ctx.strokeStyle = j === 4 ? COLORS.axis : COLORS.grid;
    ctx.beginPath();
    ctx.moveTo(x0, y);
    ctx.lineTo(x1, y);
    ctx.stroke();
  }

  ctx.fillStyle = COLORS.text3;
  ctx.font = `500 11px ${COLORS.font}`;
  ctx.textAlign = "right";
  ctx.textBaseline = "middle";
  ctx.fillText("100%", x0 - 6, y0);
  ctx.fillText("50%", x0 - 6, (y0 + y1) / 2);
  ctx.fillText("0%", x0 - 6, y1);
  ctx.textBaseline = "alphabetic";
  ctx.textAlign = "left";
  ctx.fillText(`-${Math.round(span / 60)} 分钟`, x0, H - 6);
  ctx.textAlign = "right";
  ctx.fillText("实时", x1, H - 6);

  const ser = detailSeries(card);
  const gapLimit = Math.max(4, S.interval * 4 + 2);
  ctx.save();
  ctx.beginPath();
  ctx.rect(x0, y0 - 2, x1 - x0, y1 - y0 + 4);
  ctx.clip();
  ctx.lineJoin = "round";
  ctx.lineCap = "round";
  for (const s of ser) {
    ctx.strokeStyle = s.color;
    ctx.lineWidth = 2;
    ctx.setLineDash(s.dash);
    ctx.beginPath();
    let prevT = null;
    let started = false;
    for (const snap of card.hist) {
      const v = s.val(snap);
      const t = snap.rt ?? snap.t;
      if (v == null) {
        started = false;
        continue;
      }
      if (!started || prevT == null || t - prevT > gapLimit) ctx.moveTo(X(t), Y(v));
      else ctx.lineTo(X(t), Y(v));
      started = true;
      prevT = t;
    }
    ctx.stroke();
  }
  ctx.restore();
  ctx.setLineDash([]);

  const tip = $("#d-tip");
  if (S.detailHoverX == null || S.detailHoverX < x0 || S.detailHoverX > x1 || !card.hist.length) {
    tip.hidden = true;
    return;
  }
  const tAt = now - ((x1 - S.detailHoverX) / (x1 - x0)) * span;
  let best = null;
  for (const snap of card.hist) {
    const t = snap.rt ?? snap.t;
    if (!best || Math.abs(t - tAt) < Math.abs((best.rt ?? best.t) - tAt)) best = snap;
  }
  if (!best || Math.abs((best.rt ?? best.t) - tAt) > gapLimit) {
    tip.hidden = true;
    return;
  }
  const bx = Math.round(X(best.rt ?? best.t)) + 0.5;
  ctx.strokeStyle = "rgba(255,255,255,0.28)";
  ctx.lineWidth = 1;
  ctx.beginPath();
  ctx.moveTo(bx, y0);
  ctx.lineTo(bx, y1);
  ctx.stroke();

  const rows = ser.map((s) => {
    const v = s.val(best);
    return h(
      "div",
      { class: "chart-tip-row" },
      h("i", { class: "legend-swatch", style: `background:${s.color}` }),
      s.name,
      h("b", { text: v == null ? "–" : `${fmtNum(v)}%` }),
    );
  });
  tip.replaceChildren(h("div", { class: "chart-tip-t", text: `${hhmmss(best.rt ?? best.t)}` }), ...rows);
  tip.hidden = false;
  const tw = tip.offsetWidth;
  tip.style.left = `${bx + 12 + tw > W ? Math.max(8, bx - 12 - tw) : bx + 12}px`;
}

function drawDetailCores() {
  if (!S.detailNode || $("#detail-overlay").hidden) return;
  const card = S.nodes.get(S.detailNode);
  const cores = card?.latest?.cpu?.cores || [];
  if (!cores.length) return;
  const cv = $("#d-cores");
  const ctx = cv.getContext("2d");
  const W = cv.clientWidth;
  const H = cv.clientHeight;
  const dpr = devicePixelRatio || 1;
  if (!W || !H) return;
  if (cv.width !== Math.round(W * dpr) || cv.height !== Math.round(H * dpr)) {
    cv.width = Math.round(W * dpr);
    cv.height = Math.round(H * dpr);
  }
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, W, H);

  const pad = 8;
  const gap = cores.length > 32 ? 2 : 3;
  const colW = (W - pad * 2) / cores.length;
  const maxH = H - pad * 2;
  S.detailCoreGeom = { pad, colW };

  cores.forEach((p, i) => {
    const x = pad + i * colW + gap / 2;
    const w = Math.max(2, colW - gap);
    ctx.fillStyle = "rgba(255,255,255,0.06)";
    ctx.fillRect(x, pad, w, maxH);
    const bh = Math.max(1, (Math.max(0, Math.min(100, p)) / 100) * maxH);
    ctx.fillStyle = p >= 85 ? "#fb7185" : p >= 55 ? "#fbbf24" : COLORS.cpu;
    ctx.fillRect(x, pad + (maxH - bh), w, bh);
  });
}

$("#d-scope").addEventListener("pointermove", (e) => {
  S.detailHoverX = e.offsetX;
  drawDetailScope();
});
$("#d-scope").addEventListener("pointerleave", () => {
  S.detailHoverX = null;
  $("#d-tip").hidden = true;
  drawDetailScope();
});
$("#d-cores").addEventListener("pointermove", (e) => {
  const card = S.nodes.get(S.detailNode);
  const cores = card?.latest?.cpu?.cores || [];
  if (!cores.length || !S.detailCoreGeom) return;
  const i = Math.floor((e.offsetX - S.detailCoreGeom.pad) / S.detailCoreGeom.colW);
  if (i >= 0 && i < cores.length) $("#d-cores").title = `核心 ${i}：${fmtNum(cores[i])}%`;
});
new ResizeObserver(() => {
  drawDetailScope();
  drawDetailCores();
}).observe($("#d-chart-box"));

// ───────────────────────────────────────────────────────────── Add Device modal
function refreshJumpSelect() {
  const sel = $("#a-jump");
  const cur = sel.value;
  const names = [...S.nodes.values()]
    .filter((v) => v.h.kind === "ssh" && !v.h.slurm_instance)
    .map((v) => v.h.name);
  if ([...sel.options].slice(1).map((o) => o.value).join("|") === names.join("|")) return;
  sel.replaceChildren(h("option", { value: "", text: "直连" }), ...names.map((n) => h("option", { value: n, text: n })));
  if (names.includes(cur)) sel.value = cur;
}

$("#addnode").addEventListener("submit", async (e) => {
  e.preventDefault();
  const res = $("#a-result");
  const btn = $("#a-go");
  const name = $("#a-name").value.trim();
  const host = $("#a-host").value.trim();
  const tags = $("#a-tags")
    .value.split(/[,，]/)
    .map((t) => t.trim())
    .filter(Boolean);

  res.hidden = false;
  res.replaceChildren(h("span", { text: `正在连接 ${host}...` }));
  btn.disabled = true;
  btn.textContent = "连接中...";

  try {
    const r = await api("/api/nodes", {
      method: "POST",
      body: JSON.stringify({
        name,
        host,
        port: Number($("#a-port").value) || 22,
        user: $("#a-user").value.trim(),
        jump: $("#a-jump").value,
        env_setup: $("#a-env").value.trim(),
        tags,
      }),
    });
    if (r.connected) {
      const f = r.facts || {};
      const gpus = (f.gpus || []).map((g) => shortGpu(g.name)).join("、") || "无独立 GPU";
      res.replaceChildren(
        h("span", { class: "ok", text: `已成功接入「${name}」：${shortOs(f.os || r.os)} · ${shortCpu(f.cpu)} · ${gpus}` }),
      );
      $("#addnode").reset();
      $("#a-port").value = "22";
    } else if (r.needs_key) {
      res.replaceChildren(
        h("span", { text: `已保存「${name}」，但目标设备尚未信任 NodePulse 公钥，请任选以下方式完成授权：` }),
        h("span", { text: "1) 将下方公钥粘贴至云平台 SSH 密钥设置或服务器的 ~/.ssh/authorized_keys，然后再次点击「连接并保存」：" }),
        h("pre", { text: r.public_key }),
        h("span", { text: "2) 或在本机终端执行下方命令（仅提示输入一次密码，自动安装密钥）：" }),
        h("pre", { text: r.bootstrap }),
      );
    } else {
      res.replaceChildren(h("span", { class: "err", text: `已保存「${name}」，但暂无法连接：${r.error}` }));
    }
  } catch (ex) {
    res.replaceChildren(h("span", { class: "err", text: ex.message }));
  } finally {
    btn.disabled = false;
    btn.textContent = "连接并保存";
  }
});

// ───────────────────────────────────────────────────────────── Jobs Monitor view
function renderJobs() {
  const body = $("#jobs-body");
  const jobs = [...S.jobs.values()].sort((a, b) => b.created - a.created).slice(0, 50);
  const running = jobs.filter((j) => j.status === "running" || j.status === "pending").length;

  const badge = $("#running-badge");
  badge.textContent = String(running);
  badge.hidden = running === 0;
  $("#jobs-count").textContent = `共 ${jobs.length} 条${running ? ` · ${running} 运行中` : ""}`;

  if (!jobs.length) {
    body.replaceChildren(
      h(
        "tr",
        { class: "jobs-empty" },
        h(
          "td",
          {
            colSpan: 7,
            text: "暂无运行中的任务。直接告诉你的 AI 助手需要执行的训练或计算任务，它会自动挑选健康空闲的 GPU / CPU 设备并在此处实时展示进度与日志。",
          },
        ),
      ),
    );
    return;
  }

  body.replaceChildren(
    ...jobs.map((j) => {
      const stLabel =
        (JOB_STATUS_ZH[j.status] || j.status) +
        (j.exit_code != null && j.status !== "done" ? ` (${j.exit_code})` : "");
      const hasGpu = Boolean(j.gpus);
      const resLabel = hasGpu ? `GPU ${j.gpus}` : "CPU";
      const tr = h(
        "tr",
        { "data-status": j.status, "aria-selected": String(S.selJob === j.id), tabIndex: 0 },
        h("td", {}, h("span", { class: `job-pill st-${j.status}`, text: stLabel })),
        h("td", { class: "j-id", text: j.id }),
        h("td", { text: j.node }),
        h("td", {}, h("span", { class: `res-chip ${hasGpu ? "is-gpu" : "is-cpu"}`, text: resLabel })),
        h("td", { class: "j-cmd", text: j.command, title: j.command }),
        h("td", { text: fmtAgoZh(Date.now() / 1000 - j.created) }),
        h(
          "td",
          {},
          j.status === "running"
            ? h("button", {
                class: "btn btn-danger btn-xs",
                type: "button",
                text: "停止",
                onclick: (e) => {
                  e.stopPropagation();
                  killJob(j);
                },
              })
            : "",
        ),
      );
      tr.addEventListener("click", () => selectJob(j.id));
      tr.addEventListener("keydown", (e) => {
        if (e.key === "Enter") selectJob(j.id);
      });
      return tr;
    }),
  );
}

async function killJob(j) {
  if (!confirm(`确定停止设备「${j.node}」上的任务 ${j.id} 吗？\n该任务的整个进程树将被终止。`)) return;
  try {
    upsertJob(await api(`/api/jobs/${j.id}/kill`, { method: "POST" }));
  } catch (e) {
    alert(`停止失败：${e.message}`);
  }
}

function upsertJob(j) {
  S.jobs.set(j.id, j);
  renderJobs();
  if (S.selJob === j.id) $("#log-kill").hidden = j.status !== "running";
}

function selectJob(id) {
  S.selJob = id;
  S.logOffset = 0;
  clearTimeout(S.logTimer);
  const j = S.jobs.get(id);
  $("#log-title").textContent = `任务 ${id} · ${j?.node ?? "?"} · ${j?.command ?? ""}`;
  $("#log-text").textContent = "";
  $("#log-kill").hidden = j?.status !== "running";
  $("#log-copy").hidden = false;
  renderJobs();
  pollLog();
}

async function pollLog() {
  const id = S.selJob;
  if (!id) return;
  try {
    const r = await api(`/api/jobs/${id}/log?offset=${S.logOffset}`);
    if (S.selJob !== id) return;
    const pre = $("#log-text");
    const atBottom = pre.scrollHeight - pre.scrollTop - pre.clientHeight < 32;
    if (r.text) {
      pre.textContent += r.text;
      if (pre.textContent.length > 400000) pre.textContent = pre.textContent.slice(-300000);
      if (atBottom) pre.scrollTop = pre.scrollHeight;
    }
    S.logOffset = r.offset;
    const j = S.jobs.get(id);
    const more = r.text && r.text.length >= 65536;
    if (more || j?.status === "running" || j?.status === "pending") {
      S.logTimer = setTimeout(pollLog, more ? 50 : 1000);
    } else if (!pre.textContent) {
      pre.textContent = "（暂无日志输出）";
    }
  } catch (e) {
    $("#log-text").textContent += `\n[NodePulse] 读取日志失败：${e.message}\n`;
  }
}

$("#log-kill").addEventListener("click", () => {
  const j = S.jobs.get(S.selJob);
  if (j) killJob(j);
});

$("#log-copy").addEventListener("click", async () => {
  const txt = $("#log-text").textContent;
  if (!txt) return;
  try {
    await navigator.clipboard.writeText(txt);
    const btn = $("#log-copy");
    btn.textContent = "已复制";
    setTimeout(() => {
      btn.textContent = "复制";
    }, 1400);
  } catch {
    // ignore clipboard permission issues
  }
});

// ───────────────────────────────────────────────────────────── Slurm Cluster & Instances View
function setSlurmSubView(name) {
  S.slurmSubView = name;
  $("#slurm-sub-resources").hidden = name !== "resources";
  $("#slurm-sub-instances").hidden = name !== "instances";
  for (const btn of document.querySelectorAll("#view-cluster [data-subview]")) {
    const active = btn.dataset.subview === name;
    btn.classList.toggle("is-active", active);
    btn.setAttribute("aria-selected", String(active));
  }
  if (name === "instances") renderSlurmInstances();
}

for (const btn of document.querySelectorAll("#view-cluster [data-subview]")) {
  btn.addEventListener("click", () => setSlurmSubView(btn.dataset.subview));
}

function openSlurmInstance(id) {
  S.slurmSelInst = id;
  S.slurmEditingNote = false;
  const inst = (S.slurm.instances || []).find((i) => i.id === id);
  if (inst && !isSlurmActive(inst) && $("#slurm-inst-filter").value === "active") {
    $("#slurm-inst-filter").value = "all";
  }
  setView("cluster");
  setSlurmSubView("instances");
}

function renderSlurmPendingBar() {
  const bar = $("#slurm-pending-bar");
  const items = (S.slurm.instances || []).filter((inst) => {
    if (!isSlurmActive(inst)) return false;
    const mounted = inst.nodepulse_node && S.nodes.has(inst.nodepulse_node);
    return !mounted;
  });
  if (!items.length) {
    bar.hidden = true;
    bar.replaceChildren();
    return;
  }
  bar.hidden = false;
  bar.replaceChildren(
    h("span", { class: "sp-label", text: "Slurm 实例准备中" }),
    ...items.map((inst) => {
      const reason = inst.scheduler?.reason && inst.scheduler.reason !== "None" ? ` (${inst.scheduler.reason})` : "";
      const stTxt =
        inst.scheduler?.state === "RUNNING"
          ? "正在打通 SSH..."
          : `${slurmStatusLabel(inst)}${reason}`;
      const chip = h(
        "button",
        { class: "sp-chip", type: "button", title: "点击查看 Slurm 实例详情" },
        h("i", { class: "dot is-connecting" }),
        h("span", { text: inst.name }),
        h("small", { text: `${inst.request?.partition || ""} · ${stTxt}` }),
      );
      chip.addEventListener("click", () => openSlurmInstance(inst.id));
      return chip;
    }),
  );
}

function renderSlurm() {
  const data = S.slurm || {};
  const configured = Boolean(data.configured);
  const instances = data.instances || [];
  const active = instances.filter(isSlurmActive);

  for (const el of [$("#slurm-badge"), $("#slurm-sub-badge")]) {
    el.textContent = String(active.length);
    el.hidden = active.length === 0;
  }

  renderSlurmPendingBar();

  const conn = data.platform?.connection || (configured ? "unknown" : "unconfigured");
  const pill = $("#slurm-conn-pill");
  const connText = $("#slurm-conn-text");
  if (!configured) {
    pill.className = "cluster-conn";
    connText.textContent = "尚未配置集群";
  } else if (conn === "connected") {
    pill.className = "cluster-conn is-ok";
    connText.textContent = "登录节点 · 已连接";
  } else if (conn === "unavailable") {
    pill.className = "cluster-conn is-bad";
    connText.textContent = "登录节点 · 连接异常";
  } else {
    pill.className = "cluster-conn is-wait";
    connText.textContent = "登录节点 · 连接中";
  }

  const cfg = data.config;
  if (cfg) {
    const via = cfg.bind_interface ? ` via ${cfg.bind_interface}` : "";
    $("#slurm-login-meta").textContent = `${cfg.username}@${cfg.host}:${cfg.port}${via}`;
  } else {
    $("#slurm-login-meta").textContent = "";
  }
  $("#slurm-updated").textContent = data.platform?.updated_at
    ? `更新于 ${fmtIsoTime(data.platform.updated_at)}`
    : "";

  $("#btn-slurm-refresh").hidden = !configured;
  $("#btn-slurm-create").hidden = !configured;
  $("#slurm-empty").hidden = configured;
  $("#slurm-workspace").hidden = !configured;

  const quickBtn = $("#btn-slurm-quick-import");
  if (!configured) {
    quickBtn.textContent = data.default_import_available
      ? "一键导入 ResearchCompute 配置"
      : "从 ResearchCompute 目录导入";
  }

  const errText = data.platform?.error || data.cluster?.error || "";
  const errEl = $("#slurm-error");
  errEl.hidden = !errText;
  errEl.textContent = errText;

  if (!configured) return;

  const cluster = data.cluster || { nodes: [], partitions: [] };
  const cnodes = cluster.nodes || [];
  const parts = cluster.partitions || [];
  const healthy = cnodes.filter((n) => !n.unavailable);
  const sum = (list, key) => list.reduce((a, n) => a + (n[key] || 0), 0);

  const runningCnt = active.filter((i) => i.scheduler?.state === "RUNNING").length;
  const stats = [
    [`${runningCnt} / ${active.length}`, "运行中 / 活动实例"],
    [`${Math.round(sum(healthy, "gpu_remaining"))} / ${Math.round(sum(cnodes, "gpu_total"))}`, "GPU 剩余 / 总数"],
    [`${Math.round(sum(healthy, "cpu_remaining"))} / ${Math.round(sum(cnodes, "cpu_total"))}`, "CPU 剩余 / 总数"],
    [`${healthy.filter((n) => n.state === "IDLE").length} / ${healthy.length}`, "空闲 / 正常节点"],
    [`${parts.length}`, "可见分区"],
  ];
  $("#slurm-stats").replaceChildren(
    ...stats.map(([v, k]) =>
      h("div", { class: "stat-card" }, h("span", { class: "stat-card-v", text: v }), h("span", { class: "stat-card-k", text: k })),
    ),
  );

  // Sync datalist partitions for create modal
  const partNames = [...new Set([...(cfg?.partitions || []), ...parts.map((p) => p.name)])];
  $("#sc-partitions").replaceChildren(...partNames.map((p) => h("option", { value: p })));

  renderSlurmCluster(cluster);
  renderSlurmInstances();
}

function renderSlurmCluster(cluster) {
  const parts = cluster.partitions || [];
  const cnodes = cluster.nodes || [];
  $("#slurm-cluster-time").textContent = cluster.updated_at
    ? `采集于 ${fmtIsoTime(cluster.updated_at)}`
    : "等待采集";

  const partSel = $("#slurm-part-filter");
  const prevPart = partSel.value;
  partSel.replaceChildren(
    h("option", { value: "", text: "全部分区" }),
    ...parts.map((p) => h("option", { value: p.name, text: p.name })),
  );
  if (parts.some((p) => p.name === prevPart)) partSel.value = prevPart;

  const pBody = $("#slurm-partition-rows");
  if (!parts.length) {
    pBody.replaceChildren(
      h("tr", { class: "table-empty" }, h("td", { colSpan: 9, text: "等待平台资源查询，或点击右上角「刷新」" })),
    );
  } else {
    pBody.replaceChildren(
      ...parts.map((p) => {
        const applyBtn = h("button", { class: "btn btn-ghost btn-xs", type: "button", text: "申请" });
        applyBtn.addEventListener("click", (e) => {
          e.stopPropagation();
          openSlurmCreateModal(p.name, "");
        });
        const tr = h(
          "tr",
          { class: `is-selectable${partSel.value === p.name ? " is-selected" : ""}` },
          h("td", { class: "mono-strong", text: p.name }),
          h("td", { text: (p.gpu_models || []).join(", ") || "—" }),
          h("td", { text: `${p.healthy_nodes} / ${p.nodes}` }),
          h("td", { text: String(p.idle_nodes) }),
          h("td", {
            class: p.gpu_remaining > 0 ? "num-rem" : "num-none",
            text: `${Math.round(p.gpu_remaining)} / ${Math.round(p.gpu_total)}`,
          }),
          h("td", { text: `${Math.round(p.cpu_remaining)} / ${Math.round(p.cpu_total)}` }),
          h("td", { text: p.state || "—" }),
          h("td", { text: p.accounts || "—" }),
          h("td", {}, applyBtn),
        );
        tr.addEventListener("click", () => {
          partSel.value = partSel.value === p.name ? "" : p.name;
          renderSlurmCluster(S.slurm.cluster || { nodes: [], partitions: [] });
        });
        return tr;
      }),
    );
  }

  renderSlurmNodes(cnodes);
}

function renderSlurmNodes(allNodes) {
  const partition = $("#slurm-part-filter").value;
  const mode = $("#slurm-state-filter").value;
  const search = $("#slurm-node-search").value.trim().toLowerCase();

  const list = allNodes.filter((n) => {
    if (partition && !(n.partitions || []).includes(partition)) return false;
    if (search && !`${n.name} ${n.gpu_model || ""}`.toLowerCase().includes(search)) return false;
    if (mode === "healthy" && n.unavailable) return false;
    if (mode === "idle" && n.state !== "IDLE") return false;
    if (mode === "gpu" && (n.unavailable || !(n.gpu_remaining > 0))) return false;
    if (mode === "unavailable" && !n.unavailable) return false;
    return true;
  });

  list.sort(
    (a, b) =>
      (S.slurmSortDesc ? -1 : 1) *
        ((a.unavailable ? -1 : (a.gpu_remaining ?? -1)) - (b.unavailable ? -1 : (b.gpu_remaining ?? -1))) ||
      a.name.localeCompare(b.name, undefined, { numeric: true }),
  );

  $("#slurm-node-count").textContent = `${list.length} / ${allNodes.length}`;
  const body = $("#slurm-node-rows");
  if (!list.length) {
    body.replaceChildren(
      h("tr", { class: "table-empty" }, h("td", { colSpan: 11, text: "没有符合条件的计算节点" })),
    );
    return;
  }

  body.replaceChildren(
    ...list.map((n) => {
      const stCls = n.unavailable ? "st-failed" : n.state === "IDLE" ? "st-running" : "st-pending";
      const memFree = n.memory_free_mib == null ? "—" : Math.round(n.memory_free_mib / 1024);
      const memTot = n.memory_total_mib == null ? "—" : Math.round(n.memory_total_mib / 1024);
      const applyBtn = h("button", { class: "btn btn-ghost btn-xs", type: "button", text: "申请" });
      applyBtn.addEventListener("click", () => {
        openSlurmCreateModal(partition || (n.partitions || [])[0] || "", n.name);
      });
      return h(
        "tr",
        {},
        h("td", { class: "mono-strong", text: n.name }),
        h("td", { text: (n.partitions || []).join(", ") }),
        h("td", { title: n.reason || "" }, h("span", { class: `job-pill ${stCls}`, text: n.state })),
        h("td", { text: n.gpu_model || "—" }),
        h("td", { text: `${fmtNum(n.gpu_allocated)} / ${fmtNum(n.gpu_total)}` }),
        h("td", {
          class: !n.unavailable && (n.gpu_remaining ?? 0) > 0 ? "num-rem" : "num-none",
          text: n.unavailable ? "—" : fmtNum(n.gpu_remaining),
        }),
        h("td", { text: `${fmtNum(n.cpu_allocated)} / ${fmtNum(n.cpu_total)}` }),
        h("td", { text: n.unavailable ? "—" : fmtNum(n.cpu_remaining) }),
        h("td", { text: `${memFree} / ${memTot} GiB` }),
        h("td", { text: fmtNum(n.cpu_load, 1) }),
        h("td", {}, applyBtn),
      );
    }),
  );
}

function renderSlurmInstances() {
  const all = S.slurm.instances || [];
  const mode = $("#slurm-inst-filter").value;
  const visible = all.filter((i) =>
    mode === "all" ? true : mode === "active" ? isSlurmActive(i) : !isSlurmActive(i),
  );
  if (!visible.some((i) => i.id === S.slurmSelInst)) {
    S.slurmSelInst = visible[0]?.id || null;
    S.slurmEditingNote = false;
  }

  const body = $("#slurm-inst-rows");
  if (!visible.length) {
    body.replaceChildren(
      h(
        "tr",
        { class: "table-empty" },
        h("td", { colSpan: 5, text: "暂无符合条件的实例，可点击右上角「申请实例」或切换查看全部记录" }),
      ),
    );
  } else {
    body.replaceChildren(
      ...visible.map((inst) => {
        const req = inst.request || {};
        const sch = inst.scheduler || {};
        const live = isSlurmActive(inst);
        const mounted = Boolean(inst.nodepulse_node && S.nodes.has(inst.nodepulse_node));
        const tr = h(
          "tr",
          { class: `is-selectable${inst.id === S.slurmSelInst ? " is-selected" : ""}` },
          h(
            "td",
            {},
            h("div", { style: "font-weight:600", text: inst.name }),
            h("div", { class: "cell-sub", text: inst.job_id ? `#${inst.job_id}` : inst.id.slice(0, 8) }),
          ),
          h("td", {}, h("span", { class: `job-pill ${slurmStatusClass(inst)}`, text: slurmStatusLabel(inst) })),
          h(
            "td",
            {},
            h("div", { text: sch.node || "待分配" }),
            mounted ? h("div", { class: "cell-sub", style: "color:var(--ok-text)", text: `已接入首页 · ${inst.nodepulse_node}` }) : "",
          ),
          h(
            "td",
            {},
            h("div", { text: `${req.cpus || 0} CPU · ${req.gpus || 0} GPU` }),
            h("div", { class: "cell-sub", text: `${req.memory || "—"} · ${req.partition || "—"}` }),
          ),
          h("td", { text: live ? sch.time_left || "—" : "—" }),
        );
        tr.addEventListener("click", () => {
          S.slurmSelInst = inst.id;
          S.slurmEditingNote = false;
          renderSlurmInstances();
        });
        return tr;
      }),
    );
  }

  if (!S.slurmEditingNote) renderSlurmInstanceDetail();
}

function renderSlurmInstanceDetail() {
  const box = $("#slurm-inst-detail");
  const inst = (S.slurm.instances || []).find((i) => i.id === S.slurmSelInst);
  if (!inst) {
    box.replaceChildren(
      h("h3", { text: "实例详情" }),
      h("p", { class: "panel-desc", text: "从左侧选择一个 Slurm 实例以查看状态、SSH 连接信息、首页监控联动与备注。" }),
    );
    return;
  }

  const req = inst.request || {};
  const sch = inst.scheduler || {};
  const acc = inst.access || {};
  const live = isSlurmActive(inst);
  const mounted = Boolean(inst.nodepulse_node && S.nodes.has(inst.nodepulse_node));

  const kids = [
    h(
      "div",
      { class: "id-head" },
      h(
        "div",
        {},
        h("h3", { text: inst.name }),
        h("div", {
          class: "id-sub",
          text: `作业 #${inst.job_id || "—"} · 分区 ${req.partition || "—"} · ${fmtIsoTime(inst.created_at)}`,
        }),
      ),
      h("span", { class: `job-pill ${slurmStatusClass(inst)}`, text: slurmStatusLabel(inst) }),
    ),
    h(
      "div",
      { class: "id-grid" },
      h("div", { class: "id-fact" }, h("span", { text: "计算节点" }), h("b", { text: sch.node || "待分配" })),
      h("div", { class: "id-fact" }, h("span", { text: "剩余时间" }), h("b", { text: live ? sch.time_left || "—" : "已结束" })),
      h(
        "div",
        { class: "id-fact" },
        h("span", { text: "SSH 接入" }),
        h("b", {
          text: !live
            ? "已结束"
            : acc.state === "connected"
              ? "可连接"
              : acc.endpoint
                ? "端点就绪"
                : acc.state || "等待准备",
        }),
      ),
      h(
        "div",
        { class: "id-fact" },
        h("span", { text: "首页设备同步" }),
        h("b", {
          text: mounted
            ? `已同步 (${inst.nodepulse_node})`
            : live
              ? "就绪后自动同步"
              : "已卸载",
        }),
      ),
    ),
  ];

  if (inst.destroy_requested_at && live) {
    kids.push(h("div", { class: "cluster-banner", style: "margin:0", text: "已请求销毁（scancel），等待 Slurm 平台确认终态。" }));
  }
  if (inst.error || acc.error) {
    kids.push(h("div", { class: "cluster-banner", style: "margin:0", text: inst.error || acc.error }));
  }

  const actions = h("div", { class: "id-actions" });
  if (mounted) {
    const viewBtn = h("button", { class: "btn btn-primary btn-sm", type: "button", text: "查看首页实时 GPU →" });
    viewBtn.addEventListener("click", () => {
      setView("overview");
      openDetail(inst.nodepulse_node);
    });
    actions.append(viewBtn);
  }
  if (live && sch.state === "RUNNING") {
    const sshBtn = h("button", { class: "btn btn-ghost btn-sm", type: "button", text: "获取 SSH 命令" });
    sshBtn.addEventListener("click", async () => {
      try {
        const info = await api(`/api/slurm/instances/${encodeURIComponent(inst.id)}/connection`);
        S.slurmConnCache.set(inst.id, info);
        renderSlurmInstanceDetail();
      } catch (e) {
        alert(`获取连接信息失败：${e.message}`);
      }
    });
    actions.append(sshBtn);
  }
  const diagBtn = h("button", { class: "btn btn-ghost btn-sm", type: "button", text: "刷新诊断" });
  diagBtn.addEventListener("click", async () => {
    diagBtn.disabled = true;
    try {
      await api(`/api/slurm/instances/${encodeURIComponent(inst.id)}/diagnose`, { method: "POST" });
      showToast("实例状态已刷新");
    } catch (e) {
      alert(`诊断失败：${e.message}`);
    } finally {
      diagBtn.disabled = false;
    }
  });
  actions.append(diagBtn);

  if (live) {
    const destroyBtn = h("button", { class: "btn btn-danger btn-sm", type: "button", text: "销毁实例" });
    destroyBtn.addEventListener("click", async () => {
      if (!confirm(`销毁「${inst.name}」将执行 scancel 释放资源并结束其中的计算。确定销毁？`)) return;
      try {
        await api(`/api/slurm/instances/${encodeURIComponent(inst.id)}`, { method: "DELETE" });
        S.slurmConnCache.delete(inst.id);
        showToast("已请求销毁实例");
      } catch (e) {
        alert(`销毁失败：${e.message}`);
      }
    });
    actions.append(destroyBtn);
  }
  kids.push(actions);

  const cachedConn = live ? S.slurmConnCache.get(inst.id) : null;
  if (cachedConn) {
    const copyBtn = h("button", { class: "btn btn-ghost btn-xs", type: "button", text: "复制 SSH 命令" });
    copyBtn.addEventListener("click", async () => {
      try {
        await navigator.clipboard.writeText(cachedConn.command);
        showToast("SSH 命令已复制");
      } catch {
        // ignore
      }
    });
    kids.push(
      h(
        "div",
        { class: "id-conn-box" },
        h("div", { class: "section-head" }, h("h3", { text: "独立 SSH 连接信息" }), copyBtn),
        h("pre", { text: cachedConn.command }),
        h("div", {
          class: "form-hint",
          text: `节点 ${cachedConn.host}:${cachedConn.port} · 用户 ${cachedConn.username} · 指纹 ${cachedConn.fingerprint}`,
        }),
      ),
    );
  }

  const ta = h("textarea", { placeholder: "记录用途，不影响资源使用" });
  ta.value = inst.note || "";
  ta.addEventListener("input", () => {
    S.slurmEditingNote = true;
  });
  const saveNoteBtn = h("button", { class: "btn btn-ghost btn-sm", type: "button", text: "保存备注" });
  saveNoteBtn.addEventListener("click", async () => {
    try {
      await api(`/api/slurm/instances/${encodeURIComponent(inst.id)}/note`, {
        method: "PATCH",
        body: JSON.stringify({ note: ta.value }),
      });
      S.slurmEditingNote = false;
      showToast("备注已保存");
    } catch (e) {
      alert(`保存备注失败：${e.message}`);
    }
  });
  kids.push(
    h(
      "div",
      { class: "note-box" },
      h("div", { class: "section-head" }, h("h3", { text: "实例备注" }), saveNoteBtn),
      ta,
    ),
  );

  box.replaceChildren(...kids);
}

// Cluster filters & sort listeners
$("#slurm-part-filter").addEventListener("change", () =>
  renderSlurmCluster(S.slurm.cluster || { nodes: [], partitions: [] }),
);
$("#slurm-state-filter").addEventListener("change", () =>
  renderSlurmNodes(S.slurm.cluster?.nodes || []),
);
$("#slurm-node-search").addEventListener("input", () =>
  renderSlurmNodes(S.slurm.cluster?.nodes || []),
);
$("#slurm-sort-gpu").addEventListener("click", () => {
  S.slurmSortDesc = !S.slurmSortDesc;
  $("#slurm-sort-gpu").textContent = `GPU 剩余 ${S.slurmSortDesc ? "↓" : "↑"}`;
  renderSlurmNodes(S.slurm.cluster?.nodes || []);
});
$("#slurm-inst-filter").addEventListener("change", () => renderSlurmInstances());

$("#btn-slurm-refresh").addEventListener("click", async () => {
  const btn = $("#btn-slurm-refresh");
  btn.disabled = true;
  btn.textContent = "刷新中...";
  try {
    const data = await api("/api/slurm/refresh", { method: "POST" });
    S.slurm = data;
    await api("/api/slurm/cluster/refresh", { method: "POST" }).catch(() => {});
    renderSlurm();
    showToast("集群与实例状态已刷新");
  } catch (e) {
    alert(`刷新失败：${e.message}`);
  } finally {
    btn.disabled = false;
    btn.textContent = "↻ 刷新";
  }
});

// Create Slurm instance modal
function openSlurmCreateModal(partition = "", node = "") {
  closeOverlays();
  S.slurmRequestId = makeUuid();
  $("#sc-result").hidden = true;
  const parts = S.slurm.config?.partitions || [];
  $("#sc-partition").value = partition || parts[0] || "";
  $("#sc-node").value = node || "";
  const ctx = $("#sc-context");
  if (node) {
    const info = (S.slurm.cluster?.nodes || []).find((n) => n.name === node);
    if (info) {
      ctx.hidden = false;
      ctx.textContent = `节点 ${info.name}（${info.gpu_model}）：剩余 GPU ${fmtNum(info.gpu_remaining)} / ${fmtNum(info.gpu_total)}，剩余 CPU ${fmtNum(info.cpu_remaining)} / ${fmtNum(info.cpu_total)}`;
    } else {
      ctx.hidden = true;
    }
  } else {
    ctx.hidden = true;
  }
  $("#slurm-create-overlay").hidden = false;
  $("#sc-name").focus();
}

$("#btn-slurm-create").addEventListener("click", () => openSlurmCreateModal());

for (const b of document.querySelectorAll("#sc-form [data-wt]")) {
  b.addEventListener("click", () => {
    $("#sc-walltime").value = b.dataset.wt;
  });
}

$("#sc-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const res = $("#sc-result");
  const btn = $("#sc-submit");
  res.hidden = true;
  btn.disabled = true;
  btn.textContent = "提交中...";
  try {
    const body = {
      name: $("#sc-name").value.trim(),
      partition: $("#sc-partition").value.trim(),
      node: $("#sc-node").value.trim() || null,
      gpus: Number($("#sc-gpus").value),
      cpus: Number($("#sc-cpus").value),
      memory: $("#sc-memory").value.trim(),
      walltime: $("#sc-walltime").value.trim(),
    };
    const item = await api("/api/slurm/instances", {
      method: "POST",
      headers: { "idempotency-key": S.slurmRequestId || makeUuid() },
      body: JSON.stringify(body),
    });
    S.slurmRequestId = null;
    closeOverlays();
    $("#sc-form").reset();
    $("#sc-gpus").value = "1";
    $("#sc-cpus").value = "8";
    $("#sc-memory").value = "32G";
    $("#sc-walltime").value = "04:00:00";
    openSlurmInstance(item.id);
    showToast(item.job_id ? `实例已提交（作业 #${item.job_id}）` : "申请已记录，正在核对结果");
  } catch (ex) {
    res.hidden = false;
    res.replaceChildren(h("span", { class: "err", text: ex.message }));
  } finally {
    btn.disabled = false;
    btn.textContent = "提交申请";
  }
});

// Slurm config & import modal
function openSlurmConfigModal() {
  closeOverlays();
  $("#sconf-result").hidden = true;
  const cfg = S.slurm.config;
  $("#sconf-import-path").value = S.slurm.default_import_path || "/Users/apple/Documents/ResearchCompute";
  if (cfg) {
    $("#sf-host").value = cfg.host || "";
    $("#sf-port").value = String(cfg.port || 22);
    $("#sf-user").value = cfg.username || "";
    $("#sf-iface").value = cfg.bind_interface || "";
    $("#sf-key").value = cfg.private_key || "secrets/identity";
    $("#sf-pass").value = cfg.passphrase_file || "";
    $("#sf-kh").value = cfg.known_hosts || "known_hosts";
    $("#sf-poll").value = String(cfg.poll_seconds || 20);
    $("#sf-sbin").value = cfg.slurm_bin || "";
    $("#sf-root").value = cfg.remote_root || "";
    $("#sf-parts").value = (cfg.partitions || []).join(", ");
  }
  $("#slurm-config-overlay").hidden = false;
}

$("#btn-slurm-config").addEventListener("click", openSlurmConfigModal);
$("#btn-slurm-manual-config").addEventListener("click", openSlurmConfigModal);

async function doSlurmImport(sourcePath, includeHistory) {
  const res = $("#sconf-result");
  try {
    const out = await api("/api/slurm/import", {
      method: "POST",
      body: JSON.stringify({ source: sourcePath, include_history: includeHistory }),
    });
    if (out.overview) {
      S.slurm = out.overview;
      renderSlurm();
    }
    closeOverlays();
    showToast(`已导入 Slurm 配置（历史实例 ${out.instances_imported || 0} 条）`);
  } catch (ex) {
    if (!$("#slurm-config-overlay").hidden) {
      res.hidden = false;
      res.replaceChildren(h("span", { class: "err", text: ex.message }));
    } else {
      alert(`导入失败：${ex.message}`);
    }
  }
}

$("#btn-slurm-quick-import").addEventListener("click", async () => {
  if (S.slurm.default_import_available) {
    const btn = $("#btn-slurm-quick-import");
    btn.disabled = true;
    btn.textContent = "导入并连接中...";
    try {
      await doSlurmImport(S.slurm.default_import_path || "", true);
    } finally {
      btn.disabled = false;
      btn.textContent = "一键导入 ResearchCompute 配置";
    }
  } else {
    openSlurmConfigModal();
  }
});

$("#sconf-import-go").addEventListener("click", async () => {
  const btn = $("#sconf-import-go");
  btn.disabled = true;
  btn.textContent = "导入中...";
  try {
    await doSlurmImport($("#sconf-import-path").value.trim(), $("#sconf-import-hist").checked);
  } finally {
    btn.disabled = false;
    btn.textContent = "导入";
  }
});

$("#sconf-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const res = $("#sconf-result");
  const btn = $("#sconf-save");
  res.hidden = true;
  btn.disabled = true;
  btn.textContent = "保存中...";
  try {
    const data = await api("/api/slurm/config", {
      method: "PUT",
      body: JSON.stringify({
        host: $("#sf-host").value.trim(),
        port: Number($("#sf-port").value) || 22,
        username: $("#sf-user").value.trim(),
        bind_interface: $("#sf-iface").value.trim(),
        private_key: $("#sf-key").value.trim(),
        passphrase_file: $("#sf-pass").value.trim(),
        known_hosts: $("#sf-kh").value.trim() || "known_hosts",
        poll_seconds: Number($("#sf-poll").value) || 20,
        slurm_bin: $("#sf-sbin").value.trim(),
        remote_root: $("#sf-root").value.trim(),
        partitions: $("#sf-parts").value.trim(),
      }),
    });
    S.slurm = data;
    renderSlurm();
    closeOverlays();
    showToast("Slurm 集群配置已保存");
  } catch (ex) {
    res.hidden = false;
    res.replaceChildren(h("span", { class: "err", text: ex.message }));
  } finally {
    btn.disabled = false;
    btn.textContent = "保存并连接";
  }
});

// ───────────────────────────────────────────────────────────── Wire drawer
function addWire(entries) {
  const ol = $("#wire");
  const atBottom = ol.scrollHeight - ol.scrollTop - ol.clientHeight < 32;
  for (const w of entries) {
    const failed = w.status != null && w.status !== 0;
    ol.append(
      h(
        "li",
        { "data-kind": w.kind, class: failed ? "fail" : "" },
        h("span", { class: "w-t", text: hhmmss(w.ts) }),
        h("span", { class: "w-node", text: w.node }),
        h("span", { class: "w-kind", text: w.kind }),
        h("span", { class: "w-text", text: w.text }),
        h("span", {
          class: "w-ms",
          text: failed ? `exit ${w.status}` : w.ms != null ? `${fmtNum(w.ms, w.ms < 10 ? 1 : 0)} ms` : "",
        }),
      ),
    );
  }
  while (ol.children.length > 400) ol.firstElementChild.remove();
  if (atBottom && !$("#wire-overlay").hidden) ol.scrollTop = ol.scrollHeight;
}

// ───────────────────────────────────────────────────────────── API & WebSocket
async function api(path, opts = {}) {
  const r = await fetch(path, {
    ...opts,
    headers: { "content-type": "application/json", "x-nodepulse-token": TOKEN, ...(opts.headers || {}) },
  });
  const text = await r.text();
  let body;
  try {
    body = JSON.parse(text);
  } catch {
    body = text;
  }
  if (!r.ok) throw new Error(body?.detail || body || `HTTP ${r.status}`);
  return body;
}

function setLink(cls, text) {
  $("#link").className = `conn-status ${cls}`;
  $("#link-text").textContent = text;
}

function connect() {
  const proto = location.protocol === "https:" ? "wss" : "ws";
  const ws = new WebSocket(`${proto}://${location.host}/ws?token=${encodeURIComponent(TOKEN)}`);
  S.ws = ws;
  setLink("wait", "连接中");
  ws.onmessage = (ev) => handle(JSON.parse(ev.data));
  ws.onopen = () => setLink("ok", "实时");
  ws.onclose = () => {
    setLink("bad", "重连中");
    setTimeout(connect, 2000);
  };
}

function handle(m) {
  switch (m.type) {
    case "hello": {
      S.demo = m.state.demo;
      S.interval = m.state.interval || 1;
      $("#demo-flag").hidden = !S.demo;
      for (const c of S.nodes.values()) c.el.remove();
      S.nodes.clear();
      for (const n of m.state.nodes) upsertNode(n, n.history || []);
      S.jobs.clear();
      m.jobs.forEach((j) => S.jobs.set(j.id, j));
      renderJobs();
      if (m.slurm) {
        S.slurm = m.slurm;
        renderSlurm();
      }
      $("#wire").replaceChildren();
      addWire(m.wire);
      renderTotals();
      break;
    }
    case "node":
      upsertNode(m.node);
      renderSlurmPendingBar();
      renderTotals();
      break;
    case "snap": {
      const card = S.nodes.get(m.node);
      if (card) card.addSnap(m.data, m.rtt_ms);
      break;
    }
    case "removed": {
      const card = S.nodes.get(m.node);
      if (card) {
        card.el.remove();
        S.nodes.delete(m.node);
      }
      if (S.detailNode === m.node) closeOverlays();
      refreshJumpSelect();
      renderEmptyHint();
      renderSlurmPendingBar();
      renderTotals();
      break;
    }
    case "job":
      upsertJob(m.job);
      break;
    case "slurm":
      S.slurm = m.data;
      renderSlurm();
      break;
    case "wire":
      addWire(m.entries);
      break;
  }
}

// Render loop: update dirty cards cleanly; only redraw detail chart when drawer is open
let lastChartDraw = 0;
function frame(ts) {
  let changed = false;
  for (const card of S.nodes.values()) {
    if (card.dirty) {
      card.render();
      changed = true;
    }
  }
  if (changed) {
    renderTotals();
    if (S.detailNode && !$("#detail-overlay").hidden) {
      renderDetailDrawer();
      drawDetailCores();
    }
  }
  if (S.detailNode && !$("#detail-overlay").hidden && ts - lastChartDraw > 120 && !document.hidden) {
    lastChartDraw = ts;
    drawDetailScope();
  }
  requestAnimationFrame(frame);
}

// Refresh relative timestamps once every 5 s
setInterval(() => {
  if (S.view === "jobs" && S.jobs.size) renderJobs();
  if (S.detailNode && !$("#detail-overlay").hidden) renderDetailDrawer();
}, 5000);

renderJobs();
connect();
requestAnimationFrame(frame);
