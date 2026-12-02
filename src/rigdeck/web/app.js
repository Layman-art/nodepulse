/* rigdeck deck — vanilla JS, no build step, no dependencies.
   Everything from the server is rendered with textContent (never innerHTML). */
"use strict";

const TOKEN = document.body.dataset.token;
const HIST = 300;
const cssVar = (n) => getComputedStyle(document.documentElement).getPropertyValue(n).trim();
const C = {
  gpu: cssVar("--ch-gpu"), vram: cssVar("--ch-vram"), cpu: cssVar("--ch-cpu"), mem: cssVar("--ch-mem"),
  grid: cssVar("--grid"), gridMajor: cssVar("--grid-major"), ink: cssVar("--glass-ink"), ink2: cssVar("--glass-ink-2"),
};
const FONT_TEXT = cssVar("--f-ui");
const $ = (s, r = document) => r.querySelector(s);

function h(tag, props = {}, ...kids) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(props)) {
    if (v == null) continue;
    if (k === "class") e.className = v;
    else if (k === "text") e.textContent = v;
    else if (k.startsWith("data-") || k.startsWith("aria-")) e.setAttribute(k, v);
    else e[k] = v;
  }
  for (const k of kids) if (k != null && k !== false) e.append(k instanceof Node ? k : document.createTextNode(String(k)));
  return e;
}

// ───────────────────────────────────────────── formatting
const GiB = 1024 ** 3;
function fmtGB(n, digits = 1) { return n == null ? "–" : (n / GiB).toFixed(n / GiB >= 100 ? 0 : digits); }
function fmtBytes(n) {
  if (n == null) return "–";
  if (n >= GiB) return `${(n / GiB).toFixed(1)} GB`;
  return `${Math.round(n / 1024 ** 2)} MB`;
}
function fmtRate(n) {
  if (n == null) return "–";
  if (n >= 1e6) return `${(n / 1e6).toFixed(1)} MB/s`;
  if (n >= 1e3) return `${(n / 1e3).toFixed(0)} KB/s`;
  return `${Math.round(n)} B/s`;
}
function fmtNum(n, d = 0) { return n == null || Number.isNaN(n) ? "–" : Number(n).toFixed(d); }
function fmtAgo(sec) {
  if (sec < 60) return `${Math.round(sec)} s`;
  if (sec < 3600) return `${Math.round(sec / 60)} min`;
  if (sec < 86400) return `${(sec / 3600).toFixed(1)} h`;
  return `${Math.round(sec / 86400)} d`;
}
function hhmmss(ts) { return new Date(ts * 1000).toLocaleTimeString("en-GB", { hour12: false }); }
function shortGpu(name) { return (name || "GPU").replace(/^NVIDIA\s+(GeForce\s+)?/i, ""); }
const STATUS_TEXT = { up: "Online", connecting: "Connecting", down: "Offline", idle: "Waiting", disabled: "Disabled" };

// ───────────────────────────────────────────── GPU ring gauge (SVG)
// Outer 270° arc = GPU utilisation, inner arc = VRAM in use. Ticks every 10 %.
const SVGNS = "http://www.w3.org/2000/svg";
function makeRing() {
  const svg = document.createElementNS(SVGNS, "svg");
  svg.setAttribute("viewBox", "0 0 120 120");
  svg.setAttribute("class", "ring");
  svg.setAttribute("aria-hidden", "true");
  const arc = (r) => 0.75 * 2 * Math.PI * r;
  const mk = (cls, r, dash) => {
    const c = document.createElementNS(SVGNS, "circle");
    c.setAttribute("cx", "60"); c.setAttribute("cy", "60"); c.setAttribute("r", String(r));
    c.setAttribute("class", cls);
    c.style.strokeDasharray = dash;
    svg.append(c);
    return c;
  };
  const tickGap = arc(57) / 10 - 1.2;
  mk("ticks", 57, `${Array(10).fill(`1.2 ${tickGap.toFixed(2)}`).join(" ")} 1.2 999`);
  mk("track", 50, `${arc(50)} 999`);
  const val = mk("val", 50, "0 999");
  const vtrack = mk("vtrack", 40, `${arc(40)} 999`);
  const vval = mk("vval", 40, "0 999");
  return {
    svg,
    set(util, vram) {
      val.style.strokeDasharray = `${(arc(50) * Math.max(0, Math.min(100, util))) / 100} 999`;
      const has = vram != null;
      vtrack.style.display = vval.style.display = has ? "" : "none";
      if (has) vval.style.strokeDasharray = `${(arc(40) * Math.max(0, Math.min(100, vram))) / 100} 999`;
    },
  };
}

// ───────────────────────────────────────────── state
const S = {
  nodes: new Map(), jobs: new Map(), demo: false, interval: 1,
  selJob: null, logOffset: 0, logTimer: null, ws: null,
};

// ───────────────────────────────────────────── node view
class NodeView {
  constructor(header) {
    this.el = $("#tpl-node").content.firstElementChild.cloneNode(true);
    this.hist = [];
    this.latest = null;
    this.hoverX = null;
    this.gpuEls = new Map();
    const q = (s) => this.el.querySelector(s);
    this.r = {
      statusText: q(".status-text"), name: q(".node-name"), os: q(".s-os"), addr: q(".s-addr"), cpu: q(".s-cpu"),
      mem: q(".s-mem"), net: q(".s-net"), rtt: q(".s-rtt"), tags: q(".tags"), reconnect: q(".reconnect"),
      scope: q(".scope-canvas"), scopeBox: q(".scope"), nosig: q(".nosignal"), nosigMsg: q(".nosignal-msg"), tip: q(".tip"),
      coresRow: q(".cores-row"), coresLabel: q(".cores-label"), cores: q(".cores-canvas"),
      gpuList: q(".gpu-list"), cpuVal: q(".m-cpu b"), cpuSub: q(".m-cpu .m-sub"), memVal: q(".m-mem b"), memSub: q(".m-mem .m-sub"),
    };
    this.r.reconnect.addEventListener("click", () => api(`/api/nodes/${encodeURIComponent(this.h.name)}/reconnect`, { method: "POST" }));
    const sc = this.r.scope;
    sc.addEventListener("pointermove", (e) => { this.hoverX = e.offsetX; this.drawScope(); });
    sc.addEventListener("pointerleave", () => { this.hoverX = null; this.r.tip.hidden = true; this.drawScope(); });
    this.r.cores.addEventListener("pointermove", (e) => this.coreTitle(e));
    new ResizeObserver(() => { this.drawScope(); this.drawCores(); }).observe(this.r.scopeBox);
    this.setHeader(header);
  }

  setHeader(hd) {
    this.h = hd;
    const f = hd.facts || {};
    this.el.dataset.status = hd.status;
    const since = Math.max(0, Date.now() / 1000 - hd.since);
    this.r.statusText.textContent = `${STATUS_TEXT[hd.status] || hd.status}${hd.status === "up" ? ` for ${fmtAgo(since)}` : ""}`;
    this.r.name.textContent = hd.name;
    this.r.os.textContent = f.os || hd.os || "Not detected yet";
    this.r.addr.textContent = hd.address;
    this.r.cpu.textContent = f.cpu ? `${f.cpu}, ${f.threads ?? "?"} threads` : "–";
    this.r.mem.textContent = f.mem_total ? fmtBytes(f.mem_total) : "–";
    this.r.tags.replaceChildren(...(hd.tags || []).map((t) => h("span", { text: t })));
    if (hd.kind === "demo") this.r.tags.append(h("span", { text: "demo" }));
    const live = hd.status === "up";
    this.r.nosig.hidden = live || this.hist.length > 0 && hd.status !== "down";
    this.r.nosigMsg.textContent = hd.status === "down" ? (hd.error || "Connection lost") : hd.status === "connecting" ? "Opening SSH session and starting the probe" : "";
    this.r.scope.setAttribute("aria-label", `${hd.name}: utilisation traces for the last five minutes`);
    if (hd.rtt_ms != null) this.r.rtt.textContent = `${fmtNum(hd.rtt_ms, 1)} ms round trip`;
  }

  addSnap(s, rtt) {
    this.hist.push(s);
    if (this.hist.length > HIST) this.hist.splice(0, this.hist.length - HIST);
    this.latest = s;
    if (rtt != null) this.h.rtt_ms = rtt;
    this.dirty = true;
  }

  series() {
    const out = [];
    const L = this.latest;
    if (!L && !this.hist.length) return out;
    const gpus = (L?.gpus || []);
    const multi = gpus.length > 1;
    gpus.forEach((g, i) => out.push({
      key: `g${i}`, name: multi ? `GPU${g.index}` : "GPU", color: C.gpu, dash: i === 0 ? [] : [9, 3, 2, 3],
      val: (s) => s.gpus?.[i]?.util,
    }));
    if (gpus.some((g) => !g.unified && g.mem_total)) out.push({
      key: "vram", name: "VRAM", color: C.vram, dash: [6, 4], val: (s) => {
        const gs = (s.gpus || []).filter((g) => !g.unified && g.mem_total);
        const tot = gs.reduce((a, g) => a + g.mem_total, 0);
        return tot ? 100 * gs.reduce((a, g) => a + g.mem_used, 0) / tot : null;
      },
    });
    out.push({ key: "cpu", name: "CPU", color: C.cpu, dash: [], val: (s) => s.cpu?.total });
    out.push({ key: "mem", name: "MEM", color: C.mem, dash: [2, 3], val: (s) => (s.mem?.total ? 100 * s.mem.used / s.mem.total : null) });
    return out;
  }

  drawScope() {
    const cv = this.r.scope, ctx = cv.getContext("2d");
    const W = cv.clientWidth, H = cv.clientHeight, dpr = devicePixelRatio || 1;
    if (!W || !H) return;
    if (cv.width !== Math.round(W * dpr) || cv.height !== Math.round(H * dpr)) { cv.width = Math.round(W * dpr); cv.height = Math.round(H * dpr); }
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, W, H);
    const x0 = 34, x1 = W - 62, y0 = 12, y1 = H - 20;
    const span = HIST * S.interval, now = Date.now() / 1000;
    const X = (t) => x1 - ((now - t) / span) * (x1 - x0);
    const Y = (v) => y1 - (Math.max(0, Math.min(100, v)) / 100) * (y1 - y0);

    // graticule: 10 × 4 divisions, minor ticks on the centre lines (scope convention)
    ctx.lineWidth = 1;
    for (let i = 0; i <= 10; i++) {
      const x = Math.round(x0 + (i / 10) * (x1 - x0)) + 0.5;
      ctx.strokeStyle = i === 0 || i === 10 ? C.gridMajor : C.grid;
      ctx.beginPath(); ctx.moveTo(x, y0); ctx.lineTo(x, y1); ctx.stroke();
    }
    for (let j = 0; j <= 4; j++) {
      const y = Math.round(y0 + (j / 4) * (y1 - y0)) + 0.5;
      ctx.strokeStyle = j === 0 || j === 4 ? C.gridMajor : C.grid;
      ctx.beginPath(); ctx.moveTo(x0, y); ctx.lineTo(x1, y); ctx.stroke();
    }
    ctx.strokeStyle = C.gridMajor;
    const ym = Math.round((y0 + y1) / 2) + 0.5;
    for (let i = 0; i <= 50; i++) {
      const x = Math.round(x0 + (i / 50) * (x1 - x0)) + 0.5;
      ctx.beginPath(); ctx.moveTo(x, ym - 2); ctx.lineTo(x, ym + 2); ctx.stroke();
    }
    ctx.fillStyle = C.ink2;
    ctx.font = `500 11px ${FONT_TEXT}`;
    ctx.textAlign = "right"; ctx.textBaseline = "middle";
    ctx.fillText("100%", x0 - 5, y0); ctx.fillText("50", x0 - 5, (y0 + y1) / 2); ctx.fillText("0", x0 - 5, y1);
    ctx.textBaseline = "alphabetic";
    ctx.textAlign = "left"; ctx.fillText(`−${fmtAgo(span)}`, x0, H - 5);
    ctx.textAlign = "right"; ctx.fillText("now", x1, H - 5);
    ctx.textAlign = "center"; ctx.fillText(`${fmtAgo(span / 10)} per division`, (x0 + x1) / 2, H - 5);

    const ser = this.series();
    const gapLimit = Math.max(4, S.interval * 4 + 2);
    ctx.save();
    ctx.beginPath(); ctx.rect(x0, y0 - 2, x1 - x0, y1 - y0 + 4); ctx.clip();
    ctx.lineJoin = "round"; ctx.lineCap = "round";
    const ends = [];
    for (const s of ser) {
      ctx.strokeStyle = s.color; ctx.lineWidth = 2; ctx.setLineDash(s.dash);
      ctx.shadowColor = s.color; ctx.shadowBlur = 9;  // holographic glow
      ctx.beginPath();
      let prevT = null, started = false, last = null;
      for (const snap of this.hist) {
        const v = s.val(snap), t = snap.rt ?? snap.t;
        if (v == null) { started = false; continue; }
        if (!started || prevT == null || t - prevT > gapLimit) ctx.moveTo(X(t), Y(v)); else ctx.lineTo(X(t), Y(v));
        started = true; prevT = t; last = v;
      }
      ctx.stroke();
      if (last != null) ends.push({ s, y: Y(last) });
    }
    ctx.restore();
    ctx.setLineDash([]);

    // direct labels at the trace ends, nudged apart so they never collide
    ends.sort((a, b) => a.y - b.y);
    for (let i = 1; i < ends.length; i++) if (ends[i].y - ends[i - 1].y < 13) ends[i].y = ends[i - 1].y + 13;
    const over = ends.length ? ends[ends.length - 1].y - (y1 + 2) : 0;
    if (over > 0) ends.forEach((e) => { e.y -= over; });
    ctx.font = `600 12px ${FONT_TEXT}`; ctx.textAlign = "left"; ctx.textBaseline = "middle";
    for (const e of ends) {
      ctx.strokeStyle = e.s.color; ctx.lineWidth = 2; ctx.setLineDash(e.s.dash);
      ctx.beginPath(); ctx.moveTo(x1 + 5, e.y); ctx.lineTo(x1 + 19, e.y); ctx.stroke();
      ctx.setLineDash([]);
      ctx.fillStyle = C.ink; ctx.fillText(e.s.name, x1 + 23, e.y);
    }

    // hover: crosshair + tooltip with every channel at that instant
    const tip = this.r.tip;
    if (this.hoverX == null || this.hoverX < x0 || this.hoverX > x1 || !this.hist.length) { tip.hidden = true; return; }
    const tAt = now - ((x1 - this.hoverX) / (x1 - x0)) * span;
    let best = null;
    for (const snap of this.hist) { const t = snap.rt ?? snap.t; if (!best || Math.abs(t - tAt) < Math.abs((best.rt ?? best.t) - tAt)) best = snap; }
    if (!best || Math.abs((best.rt ?? best.t) - tAt) > gapLimit) { tip.hidden = true; return; }
    const bx = Math.round(X(best.rt ?? best.t)) + 0.5;
    ctx.strokeStyle = C.ink2; ctx.lineWidth = 1;
    ctx.beginPath(); ctx.moveTo(bx, y0); ctx.lineTo(bx, y1); ctx.stroke();
    const rows = ser.map((s) => {
      const v = s.val(best);
      return h("div", {}, h("i", { class: `chip ch-${s.key.startsWith("g") ? "gpu" : s.key}` }), s.name, h("b", { text: v == null ? "–" : `${fmtNum(v)}%` }));
    });
    tip.replaceChildren(h("div", { class: "tip-t", text: `${hhmmss(best.rt ?? best.t)}, ${fmtAgo(now - (best.rt ?? best.t))} ago` }), ...rows);
    tip.hidden = false;
    const tw = tip.offsetWidth;
    tip.style.left = `${bx + 12 + tw > W ? bx - 12 - tw : bx + 12}px`;
  }

  drawCores() {
    const cores = this.latest?.cpu?.cores || [];
    const os = this.h.facts?.os_family || this.h.os;
    if (!cores.length) {
      this.r.coresRow.hidden = this.h.status !== "up" || os !== "darwin";
      this.r.coresLabel.textContent = "macOS reports total CPU only, so there is no per-core view";
      this.r.cores.parentElement.hidden = true;
      return;
    }
    this.r.coresRow.hidden = false;
    this.r.cores.parentElement.hidden = false;
    this.r.coresLabel.textContent = `Per-core load, ${cores.length} threads`;
    const cv = this.r.cores, ctx = cv.getContext("2d");
    const W = cv.clientWidth, H = cv.clientHeight, dpr = devicePixelRatio || 1;
    if (!W || !H) return;
    if (cv.width !== Math.round(W * dpr) || cv.height !== Math.round(H * dpr)) { cv.width = Math.round(W * dpr); cv.height = Math.round(H * dpr); }
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, W, H);
    const pad = 6, segs = 8, gap = 2;
    const colW = (W - 2 * pad) / cores.length;
    const segH = (H - 2 * pad - (segs - 1) * gap) / segs;
    this.coreGeom = { pad, colW };
    cores.forEach((p, i) => {
      const lit = Math.round((p / 100) * segs);
      const x = pad + i * colW + gap / 2, w = Math.max(1, colW - gap);
      for (let k = 0; k < segs; k++) {
        const y = H - pad - (k + 1) * segH - k * gap;
        ctx.fillStyle = k < lit ? C.cpu : C.grid;
        ctx.shadowColor = C.cpu; ctx.shadowBlur = k < lit ? 5 : 0;
        ctx.fillRect(x, y, w, segH);
      }
    });
  }

  coreTitle(e) {
    const cores = this.latest?.cpu?.cores || [];
    if (!cores.length || !this.coreGeom) return;
    const i = Math.floor((e.offsetX - this.coreGeom.pad) / this.coreGeom.colW);
    if (i >= 0 && i < cores.length) this.r.cores.title = `Thread ${i}: ${fmtNum(cores[i])}%`;
  }

  renderReadouts() {
    const L = this.latest;
    const gpus = L?.gpus || [];
    const factsGpus = this.h.facts?.gpus || [];
    if (!gpus.length) {
      this.gpuEls.clear();
      const msg = factsGpus.length ? "GPU telemetry unavailable" : "No GPU reported";
      this.r.gpuList.replaceChildren(h("p", { class: "empty-gpu", text: L ? msg : "" }));
    } else {
      if (this.gpuEls.size !== gpus.length) { this.gpuEls.clear(); this.r.gpuList.replaceChildren(); }
      gpus.forEach((g, i) => {
        let el = this.gpuEls.get(i);
        if (!el) {
          const rg = makeRing();
          el = {
            root: h("div", { class: "gpu" }), ring: rg, big: h("b"), tag: h("span"),
            head: h("div", { class: "gpu-head" }), name: h("span"), temp: h("span"),
            vtext: h("span"), stats: h("div", { class: "gpu-stats" }), proc: h("div", { class: "gpu-proc" }),
          };
          el.head.append(el.name, el.temp);
          const center = h("div", { class: "ring-center" }, el.big, el.tag);
          const info = h("div", { class: "gpu-info" }, el.head, h("div", { class: "vram" }, h("i", { class: "chip ch-vram" }), el.vtext), el.stats, el.proc);
          el.root.append(h("div", { class: "ring-wrap" }, rg.svg, center), info);
          this.gpuEls.set(i, el);
          this.r.gpuList.append(el.root);
        }
        el.name.textContent = g.unified ? g.name : shortGpu(g.name);
        el.tag.textContent = g.unified ? "GPU load" : `GPU${g.index} load`;
        el.temp.textContent = g.temp != null ? `${fmtNum(g.temp)} °C` : "";
        el.root.classList.toggle("hot", (g.temp ?? 0) >= 83);
        el.big.replaceChildren(fmtNum(g.util), h("small", { text: "%" }));
        const vpct = !g.unified && g.mem_total ? (100 * g.mem_used) / g.mem_total : null;
        el.ring.set(g.util ?? 0, vpct);
        el.vtext.textContent = g.unified
          ? `Unified memory in use ${fmtBytes(g.mem_used)}`
          : `VRAM ${fmtGB(g.mem_used)} / ${fmtGB(g.mem_total)} GB`;
        el.vtext.parentElement.title = g.unified ? "" : "Inner ring of the gauge";
        const st = [];
        if (g.power != null) st.push(["Power", `${fmtNum(g.power)} W`]);
        if (g.power_limit != null) st.push(["Cap", `${fmtNum(g.power_limit)} W`]);
        if (g.fan != null) st.push(["Fan", `${fmtNum(g.fan)}%`]);
        if (g.clock != null) st.push(["SM", `${fmtNum(g.clock)} MHz`]);
        el.stats.replaceChildren(...st.map(([k, v]) => h("span", {}, h("em", { text: k }), v)));
        el.stats.hidden = !st.length;
        const p = (g.procs || []).slice().sort((a, b) => (b.mem || 0) - (a.mem || 0));
        el.proc.textContent = p.length ? `${p[0].name}${p[0].mem != null ? `, ${fmtBytes(p[0].mem)}` : ""}, pid ${p[0].pid}${p.length > 1 ? ` (+${p.length - 1} more)` : ""}` : (g.unified ? "" : "No compute processes");
      });
    }
    const cpu = L?.cpu?.total;
    this.r.cpuVal.textContent = fmtNum(cpu);
    this.r.cpuSub.textContent = L?.load ? `Load ${L.load.map((x) => fmtNum(x, 2)).join("  ")}` : "";
    const m = L?.mem;
    this.r.memVal.textContent = m ? fmtGB(m.used) : "–";
    this.r.memVal.nextSibling ? (this.r.memVal.nextSibling.textContent = ` / ${m ? fmtGB(m.total, 0) : "–"} GB`) : this.r.memVal.after(` / ${m ? fmtGB(m.total, 0) : "–"} GB`);
    this.r.memSub.textContent = m && m.swap_total ? `Swap ${fmtBytes(m.swap_used)} of ${fmtBytes(m.swap_total)}` : "";
    this.r.net.textContent = L?.net ? `In ${fmtRate(L.net.rx)}, out ${fmtRate(L.net.tx)}` : "–";
    if (this.h.rtt_ms != null) this.r.rtt.textContent = `${fmtNum(this.h.rtt_ms, 1)} ms round trip`;
  }

  render() {
    this.renderReadouts();
    this.drawCores();
    this.dirty = false;
  }
}

// ───────────────────────────────────────────── rack management
function upsertNode(header, history) {
  let v = S.nodes.get(header.name);
  if (!v) {
    v = new NodeView(header);
    S.nodes.set(header.name, v);
    $("#rack").append(v.el);
  } else {
    v.setHeader({ ...v.h, ...header });
  }
  if (history) { v.hist = history.slice(-HIST); v.latest = v.hist[v.hist.length - 1] || header.latest || null; }
  v.setHeader(v.h);
  v.render();
  v.drawScope();
  refreshNodeSelect();
  renderEmpty();
}

function renderEmpty() {
  let e = $("#empty-rack");
  const real = [...S.nodes.values()].filter((n) => n.h.kind !== "local");
  if (real.length || S.demo) { e?.remove(); return; }
  if (!e) {
    e = h("div", { class: "unit", id: "empty-rack" }, h("div", { class: "ear" }),
      h("div", { class: "face empty-rack" },
        h("p", {}, "Only this Mac is in the rack. Add a machine from a terminal, and it appears here within seconds:"),
        h("p", { style: "margin-top:8px" }, h("code", { text: "rigdeck node add desk --host 192.168.1.20 --user you" })),
        h("p", { style: "margin-top:8px" }, "It asks the password once, installs a dedicated key, and never stores the password.")),
      h("div", { class: "ear" }));
    $("#rack").append(e);
  }
}

function renderTotals() {
  let up = 0, total = 0, gpus = 0, vu = 0, vt = 0, pw = 0, hasPw = false, thr = 0, busy = 0;
  for (const v of S.nodes.values()) {
    if (v.h.status === "disabled") continue;
    total++;
    if (v.h.status !== "up") continue;
    up++;
    const L = v.latest;
    const t = v.h.facts?.threads || L?.cpu?.cores?.length || 0;
    thr += t;
    if (L?.cpu?.total != null) busy += (L.cpu.total / 100) * t;
    for (const g of L?.gpus || []) {
      if (g.unified) continue;
      gpus++; vu += g.mem_used || 0; vt += g.mem_total || 0;
      if (g.power != null) { pw += g.power; hasPw = true; }
    }
  }
  $("#t-nodes").replaceChildren(`${up}`, h("small", { text: `of ${total}` }));
  $("#t-gpus").textContent = `${gpus}`;
  $("#t-vram").replaceChildren(vt ? `${fmtGB(vu)}` : "–", h("small", { text: vt ? `of ${fmtGB(vt)} GB` : "" }));
  $("#t-power").replaceChildren(hasPw ? `${Math.round(pw)}` : "–", h("small", { text: hasPw ? "W" : "" }));
  $("#t-threads").replaceChildren(`${thr}`, h("small", { text: thr ? `${Math.round((100 * busy) / thr)}% busy` : "" }));
}

// ───────────────────────────────────────────── jobs
function refreshJumpSelect() {
  const sel = $("#a-jump");
  const cur = sel.value;
  const names = [...S.nodes.values()].filter((v) => v.h.kind === "ssh").map((v) => v.h.name);
  if ([...sel.options].slice(1).map((o) => o.value).join("|") === names.join("|")) return;
  sel.replaceChildren(h("option", { value: "", text: "Direct" }), ...names.map((n) => h("option", { value: n, text: n })));
  if (names.includes(cur)) sel.value = cur;
}

$("#addnode").addEventListener("submit", async (e) => {
  e.preventDefault();
  const res = $("#a-result"), btn = $("#a-go");
  const name = $("#a-name").value.trim();
  res.hidden = false;
  res.replaceChildren(h("span", { text: `Connecting to ${$("#a-host").value.trim()}` }));
  btn.disabled = true;
  try {
    const r = await api("/api/nodes", { method: "POST", body: JSON.stringify({
      name, host: $("#a-host").value.trim(), port: Number($("#a-port").value) || 22, user: $("#a-user").value.trim(),
      jump: $("#a-jump").value, env_setup: $("#a-env").value.trim(),
    }) });
    if (r.connected) {
      const f = r.facts || {};
      const gpus = (f.gpus || []).map((g) => shortGpu(g.name)).join(", ") || "no NVIDIA GPU";
      res.replaceChildren(h("span", { class: "ok", text: `Connected ${name}: ${f.os || r.os}, ${f.cpu || "CPU"}, ${gpus}. It is now in the rack above.` }));
    } else if (r.needs_key) {
      res.replaceChildren(
        h("span", { text: `Saved ${name}, but the machine doesn't accept rigdeck's key yet. Either:` }),
        h("span", { text: "Paste this key into the provider's SSH-key settings (or the server's ~/.ssh/authorized_keys), then press Connect again:" }),
        h("pre", { text: r.public_key }),
        h("span", { text: "Or run this in your own terminal. It asks the password once and installs the key:" }),
        h("pre", { text: r.bootstrap }));
    } else {
      res.replaceChildren(h("span", { class: "form-error", text: `Saved ${name}, but it isn't reachable yet: ${r.error}` }));
    }
  } catch (ex) {
    res.replaceChildren(h("span", { class: "form-error", text: ex.message }));
  } finally {
    btn.disabled = false;
  }
});

function refreshNodeSelect() {
  refreshJumpSelect();
  const sel = $("#j-node");
  const cur = sel.value;
  const names = [...S.nodes.values()].filter((v) => v.h.kind !== "demo" && v.h.status !== "disabled").map((v) => v.h.name);
  const want = ["auto", ...names];
  const have = [...sel.options].map((o) => o.value);
  if (want.join("|") === have.join("|")) return;
  sel.replaceChildren(h("option", { value: "auto", text: "Least-loaded GPU" }), ...names.map((n) => h("option", { value: n, text: n })));
  if (want.includes(cur)) sel.value = cur;
}

function renderJobs() {
  const body = $("#jobs-body");
  const jobs = [...S.jobs.values()].sort((a, b) => b.created - a.created).slice(0, 40);
  if (!jobs.length) {
    body.replaceChildren(h("tr", { class: "jobs-empty" }, h("td", { colSpan: 7, text: "No jobs yet. Run one above, or with rigdeck run from a terminal." })));
    return;
  }
  body.replaceChildren(...jobs.map((j) => {
    const tr = h("tr", { "data-status": j.status, "aria-selected": String(S.selJob === j.id), tabIndex: 0 },
      h("td", { class: "j-st" }, h("i", { class: "led" }), j.status + (j.exit_code != null && j.status !== "done" ? ` (${j.exit_code})` : "")),
      h("td", { text: j.id }), h("td", { text: j.node }), h("td", { text: j.gpus || "–" }),
      h("td", { class: "j-cmd", text: j.command, title: j.command }),
      h("td", { text: fmtAgo(Date.now() / 1000 - j.created) + " ago" }),
      h("td", {}, j.status === "running" ? h("button", { class: "key key-small", type: "button", text: "Kill", onclick: (e) => { e.stopPropagation(); killJob(j); } }) : ""));
    tr.addEventListener("click", () => selectJob(j.id));
    tr.addEventListener("keydown", (e) => { if (e.key === "Enter") selectJob(j.id); });
    return tr;
  }));
}

async function killJob(j) {
  if (!confirm(`Kill job ${j.id} on ${j.node}? Its whole process tree is terminated.`)) return;
  try { upsertJob(await api(`/api/jobs/${j.id}/kill`, { method: "POST" })); } catch (e) { alert(e.message); }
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
  $("#log-title").textContent = `Job ${id} on ${j?.node ?? "?"}: ${j?.command ?? ""}`;
  $("#log-text").textContent = "";
  $("#log-kill").hidden = j?.status !== "running";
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
    const atBottom = pre.scrollHeight - pre.scrollTop - pre.clientHeight < 30;
    if (r.text) {
      pre.textContent += r.text;
      if (pre.textContent.length > 400000) pre.textContent = pre.textContent.slice(-300000);
      if (atBottom) pre.scrollTop = pre.scrollHeight;
    }
    S.logOffset = r.offset;
    const j = S.jobs.get(id);
    const more = r.text && r.text.length >= 65536;
    if (more || j?.status === "running" || j?.status === "pending") S.logTimer = setTimeout(pollLog, more ? 50 : 1000);
    else if (!pre.textContent) pre.textContent = "(empty log)";
  } catch (e) {
    $("#log-text").textContent += `\n[rigdeck] could not read the log: ${e.message}\n`;
  }
}

$("#launch").addEventListener("submit", async (e) => {
  e.preventDefault();
  const btn = $("#j-run"), err = $("#j-error");
  err.hidden = true;
  btn.disabled = true; btn.textContent = $("#j-sync").value.trim() ? "Uploading" : "Starting";
  try {
    const j = await api("/api/jobs", { method: "POST", body: JSON.stringify({
      node: $("#j-node").value, command: $("#j-cmd").value, gpus: $("#j-gpus").value.trim() || "auto", workdir: $("#j-wd").value.trim(), sync: $("#j-sync").value.trim(),
    }) });
    upsertJob(j);
    selectJob(j.id);
  } catch (ex) {
    err.textContent = ex.message; err.hidden = false;
  } finally {
    btn.disabled = false; btn.textContent = "Run job";
  }
});
$("#log-kill").addEventListener("click", () => { const j = S.jobs.get(S.selJob); if (j) killJob(j); });

// ───────────────────────────────────────────── wire
function addWire(entries) {
  const ol = $("#wire");
  const box = ol;
  const atBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 30;
  for (const w of entries) {
    const failed = w.status != null && w.status !== 0;
    ol.append(h("li", { "data-kind": w.kind, class: failed ? "fail" : "" },
      h("span", { class: "w-t", text: hhmmss(w.ts) }), h("span", { class: "w-node", text: w.node }),
      h("span", { class: "w-kind", text: w.kind }), h("span", { class: "w-text", text: w.text }),
      h("span", { class: "w-ms", text: failed ? `exit ${w.status}` : w.ms != null ? `${fmtNum(w.ms, w.ms < 10 ? 1 : 0)} ms` : "" })));
  }
  while (ol.children.length > 400) ol.firstElementChild.remove();
  if (atBottom) box.scrollTop = box.scrollHeight;
}

// ───────────────────────────────────────────── transport
async function api(path, opts = {}) {
  const r = await fetch(path, { ...opts, headers: { "content-type": "application/json", "x-rigdeck-token": TOKEN, ...(opts.headers || {}) } });
  const text = await r.text();
  let body; try { body = JSON.parse(text); } catch { body = text; }
  if (!r.ok) throw new Error(body?.detail || body || `HTTP ${r.status}`);
  return body;
}

function setLink(cls, text) {
  const l = $("#link");
  l.className = `link ${cls}`;
  $("#link-text").textContent = text;
}

function connect() {
  const proto = location.protocol === "https:" ? "wss" : "ws";
  const ws = new WebSocket(`${proto}://${location.host}/ws?token=${encodeURIComponent(TOKEN)}`);
  S.ws = ws;
  setLink("wait", "Connecting");
  ws.onmessage = (ev) => handle(JSON.parse(ev.data));
  ws.onopen = () => setLink("ok", "Deck live");
  ws.onclose = () => { setLink("bad", "Deck server unreachable, retrying"); setTimeout(connect, 2000); };
}

function handle(m) {
  switch (m.type) {
    case "hello": {
      S.demo = m.state.demo; S.interval = m.state.interval || 1;
      $("#demo-flag").hidden = !S.demo;
      for (const v of S.nodes.values()) v.el.remove();
      S.nodes.clear();
      for (const n of m.state.nodes) upsertNode(n, n.history || []);
      S.jobs.clear(); m.jobs.forEach((j) => S.jobs.set(j.id, j)); renderJobs();
      $("#wire").replaceChildren(); addWire(m.wire);
      renderTotals();
      break;
    }
    case "node": upsertNode(m.node); renderTotals(); break;
    case "snap": {
      const v = S.nodes.get(m.node);
      if (v) { v.addSnap(m.data, m.rtt_ms); if (v.r.nosig.hidden === false && v.h.status === "up") v.r.nosig.hidden = true; }
      break;
    }
    case "removed": { const v = S.nodes.get(m.node); if (v) { v.el.remove(); S.nodes.delete(m.node); } refreshNodeSelect(); break; }
    case "job": upsertJob(m.job); break;
    case "wire": addWire(m.entries); break;
  }
}

// render loop: readouts when new data arrives, scopes at ~12 fps so traces scroll smoothly
let lastScope = 0;
function frame(ts) {
  let changed = false;
  for (const v of S.nodes.values()) if (v.dirty) { v.render(); changed = true; }
  if (changed) renderTotals();
  if (ts - lastScope > 80 && !document.hidden) {
    lastScope = ts;
    for (const v of S.nodes.values()) v.drawScope();
  }
  requestAnimationFrame(frame);
}

setInterval(() => {
  $("#clock").textContent = new Date().toLocaleTimeString("en-GB", { hour12: false });
  for (const v of S.nodes.values()) if (v.h.status === "up") v.setHeader(v.h);
}, 1000);

document.body.classList.add("warm");
setTimeout(() => document.body.classList.remove("warm"), 1500);
renderJobs();
connect();
requestAnimationFrame(frame);
