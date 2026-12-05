"use strict";
/* Personal Health Hub web UI. Talks only to same-origin /api/*; never holds a token. */
(function () {
const $view = document.getElementById("view");
const API = "../api/";

/* ---------- helpers ---------- */
const esc = s => String(s == null ? "" : s).replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;","\"":"&quot;","'":"&#39;"}[c]));
const isNum = v => typeof v === "number" && isFinite(v);
const fx = (v, d = 0) => isNum(v) ? v.toFixed(d) : "–";
/* glucose: API stores mg/dL; display mmol/L (÷18.016, 1 decimal). Thresholds 70/180 mg/dL = 3.9/10.0 mmol/L. */
const MMOL = 18.016, mmol = v => isNum(v) ? v / MMOL : v, gfx = v => fx(mmol(v), 1), gArr = a => (a || []).map(mmol), G1 = v => v.toFixed(1);
/* minutes relative to the wake day's midnight (negative = the evening before) -> "23:27" */
const clockMin = m => { if (!isNum(m)) return "–"; const t = ((Math.round(m) % 1440) + 1440) % 1440; return `${String(Math.floor(t / 60)).padStart(2, "0")}:${String(t % 60).padStart(2, "0")}`; };
const clamp = (v, a, b) => Math.max(a, Math.min(b, v));
const pad = n => String(n).padStart(2, "0");
const hktDate = new Intl.DateTimeFormat("en", {timeZone:"Asia/Hong_Kong", year:"numeric", month:"2-digit", day:"2-digit"});
const todayStr = () => { const p = Object.fromEntries(hktDate.formatToParts(new Date()).map(({type,value}) => [type,value])); return `${p.year}-${p.month}-${p.day}`; };
const daysBetween = (a, b) => Math.round((Date.parse(b + "T00:00:00Z") - Date.parse(a + "T00:00:00Z")) / 86400000);
const mdAgo = (s, n) => new Date(Date.parse(s + "T00:00:00Z") - n * 86400000).toISOString().slice(0, 10);
const md2 = s => { const [, m, d] = s.split("-"); return `${+m}/${+d}`; };
const mdCn = s => { const [, m, d] = s.split("-"); return `${+m}月${+d}日`; };
const dur = s => { if (!isNum(s)) return "–"; const h = Math.floor(s / 3600), m = Math.round((s % 3600) / 60); return h ? `${h}h${pad(m)}` : `${m} 分`; };
const hm = s => { if (!isNum(s)) return "–"; const h = Math.floor(s / 3600), m = Math.round((s % 3600) / 60); return `${h}h${pad(m)}`; };
const km = m => isNum(m) && m > 0 ? (m / 1000).toFixed(m >= 10000 ? 0 : 1) + " km" : "";
const localTime = iso => { if (!iso) return "–"; const d = new Date(/Z|[+-]\d\d:?\d\d$/.test(iso) ? iso : iso.replace(" ", "T") + "Z"); return isNaN(d) ? iso : `${d.getMonth()+1}月${d.getDate()}日 ${pad(d.getHours())}:${pad(d.getMinutes())}`; };
const ago = mins => !isNum(mins) ? "" : mins < 60 ? `${Math.round(mins)} 分钟前` : mins < 2880 ? `${Math.round(mins / 60)} 小时前` : `${Math.round(mins / 1440)} 天前`;
const SPORT = {ride:"骑行", run:"跑步", swim:"游泳", walk:"步行", row:"划船", strength:"力量", other:"其他", unknown:"未知"};
const KIND = {illness:"生病", injury:"受伤", travel:"出差", life_stress:"生活压力", sleep_disruption:"睡眠被打断", equipment:"器材", race:"比赛", training_camp:"集训", rest:"休息", nutrition:"饮食", note:"备注"};
const PKEY = {goal:"目标", target_event:"目标赛事", availability:"可训练时间", constraints:"限制", preferences:"偏好", training_background:"训练背景", health_context_user_stated:"健康情况（自述）", notes:"备注"};

function srcName(s) {
  if (!s) return "";
  if (s.startsWith("healthkit:")) { const b = s.slice(10); if (/ottai/i.test(b)) return "Ottai CGM"; if (/dexcom/i.test(b)) return "Dexcom"; if (/libre|abbott/i.test(b)) return "Libre"; return "Apple 健康"; }
  if (s.startsWith("intervals")) return "intervals.icu";
  if (s.startsWith("healthkit_apple")) return "Apple 健康";
  if (s.startsWith("garmin")) return "Garmin";
  return s.split(":")[0];
}

/* ---------- API ---------- */
class ApiError extends Error { constructor(status, detail) { super(detail || String(status)); this.status = status; this.detail = detail; } }
const cache = new Map();
async function api(path, opts = {}) {
  const key = opts.method || opts.noCache ? null : path;
  if (key && cache.has(key) && Date.now() - cache.get(key).t < 60000) return cache.get(key).v;
  let res;
  try {
    res = await fetch(API + path, {credentials: "same-origin", cache: opts.noCache ? "no-store" : undefined, headers: {"Accept": "application/json", ...(opts.body ? {"Content-Type": "application/json"} : {})}, signal: opts.signal, method: opts.method || "GET", body: opts.body ? JSON.stringify(opts.body) : undefined, redirect: "manual"});
  } catch (e) { if (e.name === "AbortError") throw e; throw new ApiError(0, "network"); }
  // a 403 is the login wall, except the hub's own "this action needs a signed-in user", which the card explains
  if (res.status === 403 && (await res.clone().text()).includes('"confirmation_requires_signed_in_user"')) throw new ApiError(403, "confirmation_requires_signed_in_user");
  if (res.type === "opaqueredirect" || res.status === 403) throw new ApiError(401, "unauthorized");
  let data = null; const txt = await res.text();
  try { data = txt ? JSON.parse(txt) : null; } catch (e) { data = null; }
  if (res.status === 401) throw new ApiError(401, (data && typeof data.detail === "string") ? data.detail : "unauthorized");
  if (!res.ok) throw new ApiError(res.status, data && (typeof data.detail === "string" ? data.detail : JSON.stringify(data.detail)) || txt.slice(0, 80));
  if (key && (!opts.shouldCache || opts.shouldCache())) cache.set(key, {t: Date.now(), v: data});
  return data;
}
const tryApi = (p, opts = {}) => api(p, opts).catch(e => { if (e.status === 401) throw e; return {__error: e}; });
const clearCache = () => cache.clear();

/* ---------- markdown (escaped first, then a small safe subset) ---------- */
function md(src) {
  const inline = t => esc(t).replace(/`([^`]+)`/g, "<code>$1</code>").replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>").replace(/(^|[^*])\*([^*\s][^*]*)\*/g, "$1<em>$2</em>");
  const out = []; let list = null, para = [];
  const flushP = () => { if (para.length) { out.push(`<p>${para.map(inline).join("<br>")}</p>`); para = []; } };
  const flushL = () => { if (list) { out.push(`<${list.t}>${list.items.map(i => `<li>${inline(i)}</li>`).join("")}</${list.t}>`); list = null; } };
  for (const raw of String(src || "").split(/\r?\n/)) {
    const line = raw.replace(/\s+$/, "");
    let m;
    if (!line.trim()) { flushP(); flushL(); continue; }
    if ((m = line.match(/^\s*#{1,6}\s+(.*)/))) { flushP(); flushL(); out.push(`<h4>${inline(m[1])}</h4>`); continue; }
    if ((m = line.match(/^\s*[-*•]\s+(.*)/))) { flushP(); if (!list || list.t !== "ul") { flushL(); list = {t: "ul", items: []}; } list.items.push(m[1]); continue; }
    if ((m = line.match(/^\s*\d+[.)]\s+(.*)/))) { flushP(); if (!list || list.t !== "ol") { flushL(); list = {t: "ol", items: []}; } list.items.push(m[1]); continue; }
    flushL(); para.push(line.trim());
  }
  flushP(); flushL();
  return out.join("");
}

/* ---------- charts (inline SVG) ---------- */
function ring(frac, color, big, small) {
  const r = 38, c = 2 * Math.PI * r, f = isNum(frac) ? clamp(frac, 0, 1) : 0;
  return `<svg viewBox="0 0 100 100" style="width:100%;max-width:110px" role="img" aria-label="${esc(big)} ${esc(small)}">
    <circle cx="50" cy="50" r="${r}" fill="none" stroke="var(--soft)" stroke-width="9"/>
    ${isNum(frac) ? `<circle cx="50" cy="50" r="${r}" fill="none" stroke="${color}" stroke-width="9" stroke-linecap="round" stroke-dasharray="${(f * c).toFixed(1)} ${c.toFixed(1)}" transform="rotate(-90 50 50)"/>` : ""}
    <text x="50" y="52" text-anchor="middle" style="font-size:19px;font-weight:500;fill:var(--tx)">${esc(big)}</text>
    <text x="50" y="67" text-anchor="middle" style="font-size:10px;fill:var(--tx3)">${esc(small)}</text></svg>`;
}
function spark(vals, color, h = 30) {
  const pts = vals.map((v, i) => [i, v]).filter(p => isNum(p[1]));
  if (pts.length < 2) return `<div class="muted" style="height:${h}px;display:flex;align-items:center">数据不足</div>`;
  const n = vals.length - 1 || 1, ys = pts.map(p => p[1]), lo = Math.min(...ys), hi = Math.max(...ys), sp = hi - lo || 1;
  const P = pts.map(([i, v]) => `${(i / n * 100).toFixed(1)},${(h - 3 - (v - lo) / sp * (h - 6)).toFixed(1)}`).join(" ");
  const last = pts[pts.length - 1];
  return `<svg class="chart" viewBox="0 0 100 ${h}" preserveAspectRatio="none" style="height:${h}px"><polyline fill="none" stroke="${color}" stroke-width="1.6" vector-effect="non-scaling-stroke" points="${P}"/><circle cx="${(last[0] / n * 100).toFixed(1)}" cy="${(h - 3 - (last[1] - lo) / sp * (h - 6)).toFixed(1)}" r="2" fill="${color}"/></svg>`;
}
const CW = () => clamp(($view.clientWidth || 360) - 40, 280, 1000);
const CWS = () => Math.min(CW(), 360);
/* round tick values (1/2/5 x 10^n) inside [lo, hi] */
function niceTicks(lo, hi, n = 4) {
  const raw = (hi - lo) / n, mag = Math.pow(10, Math.floor(Math.log10(raw || 1))), f = raw / mag;
  const step = (f <= 1 ? 1 : f <= 2 ? 2 : f <= 5 ? 5 : 10) * mag, out = [];
  for (let v = Math.ceil(lo / step) * step; v <= hi + 1e-9; v += step) out.push(+v.toFixed(6));
  return out;
}
/* Chart registry for the scrub crosshair (press-and-drag on touch, hover with a mouse).
   Reset on every render; each chart wrapper carries data-ch = its index here. */
let CH = [];
const tipNum = v => !isNum(v) ? "–" : Math.abs(v) >= 100 ? Math.round(v).toLocaleString() : Math.abs(v) >= 10 ? v.toFixed(0) : v.toFixed(1);
const wrapChart = (spec, svg) => `<div class="cw" data-ch="${CH.push(spec) - 1}">${svg}<div class="tip" hidden></div></div>`;

/* what a glucose chart left out: nothing is filled in */
function gapNote(list, span) {
  const short = (list || []).filter(g => g.kind === "interpolated"), long = (list || []).filter(g => g.kind === "missing");
  return (short.length ? `<div class="muted">虚线：插值，仅显示（不超过 20 分钟，不参与任何计算）。</div>` : "") +
    (long.length ? `<div class="muted">断联未补齐：${long.map(g => esc(span(g))).join("、")}</div>` : "");
}

/* series: [{vals:[...], color, dash, width, name, fmt}] or {area:[lo[], hi[]], name}; o.tipLabels = full x labels */
function lineChart(labels, series, o = {}) {
  const W = o.w || CW(), H = o.h || 200, L = 34, R = 8, T = 10, B = 22;
  const all = series.flatMap(s => s.area ? s.area.flat() : s.vals).filter(isNum).concat(o.extra || []);
  if (!all.length) return `<div class="empty">没有数据</div>`;
  let lo = Math.min(...all), hi = Math.max(...all); if (o.min != null) lo = Math.min(lo, o.min); if (o.max != null) hi = Math.max(hi, o.max);
  const padv = (hi - lo) * 0.08 || 1; lo -= padv; hi += padv;
  const n = Math.max(labels.length - 1, 1), X = i => L + i / n * (W - L - R), Y = v => T + (hi - v) / (hi - lo) * (H - T - B);
  let g = "";
  (o.bands || []).forEach(b => { const y1 = Y(Math.min(b.to, hi)), y2 = Y(Math.max(b.from, lo)); if (y2 > y1) g += `<rect x="${L}" y="${y1.toFixed(1)}" width="${W - L - R}" height="${(y2 - y1).toFixed(1)}" fill="${b.color}" opacity="${b.op || 0.12}"/>${b.label ? `<text x="${W - R - 2}" y="${(y1 + 11).toFixed(1)}" text-anchor="end" style="fill:${b.tcolor || "var(--tx3)"}">${esc(b.label)}</text>` : ""}`; });
  for (const v of niceTicks(lo, hi)) g += `<line x1="${L}" x2="${W - R}" y1="${Y(v).toFixed(1)}" y2="${Y(v).toFixed(1)}" stroke="var(--line)"/><text x="${L - 5}" y="${(Y(v) + 3).toFixed(1)}" text-anchor="end">${v}</text>`;
  if (o.zero && lo < 0 && hi > 0) g += `<line x1="${L}" x2="${W - R}" y1="${Y(0)}" y2="${Y(0)}" stroke="var(--line2)"/>`;
  const step = Math.ceil(labels.length / Math.max(3, Math.floor(W / 90)));
  labels.forEach((lb, i) => { if (o.xEvery ? i % o.xEvery === 0 : i % step === 0 || i === labels.length - 1 && labels.length - 1 - (Math.floor((labels.length - 1) / step) * step) > step / 2) g += `<text x="${X(i).toFixed(1)}" y="${H - 6}" text-anchor="middle">${esc(lb)}</text>`; });
  series.forEach(s => {
    if (s.area) { const up = s.area[1], dn = s.area[0]; let d = ""; up.forEach((v, i) => { if (isNum(v)) d += (d ? "L" : "M") + X(i).toFixed(1) + "," + Y(v).toFixed(1); }); for (let i = dn.length - 1; i >= 0; i--) if (isNum(dn[i])) d += "L" + X(i).toFixed(1) + "," + Y(dn[i]).toFixed(1); if (d) g += `<path d="${d}Z" fill="${s.color}" opacity="${s.op || 0.18}"/>`; return; }
    let d = "", pen = false, gap = 0;
    let joins = "", last = null;      // s.interp: longer holes up to that many slots are joined dashed, for display only
    s.vals.forEach((v, i) => { if (isNum(v)) { const solid = pen && gap <= (s.bridge || 0);
      if (!solid && pen && gap <= (s.interp || 0)) joins += `M${last}L${X(i).toFixed(1)},${Y(v).toFixed(1)}`;
      d += (solid ? "L" : "M") + X(i).toFixed(1) + "," + Y(v).toFixed(1); last = X(i).toFixed(1) + "," + Y(v).toFixed(1); pen = true; gap = 0; } else gap++; });
    if (joins) g += `<path class="interp" d="${joins}" fill="none" stroke="${s.color}" stroke-width="${s.width || 2}" stroke-dasharray="3 4" opacity=".7"/>`;
    g += `<path d="${d}" fill="none" stroke="${s.color}" stroke-width="${s.width || 2}" ${s.dash ? 'stroke-dasharray="4 3"' : ""} stroke-linejoin="round" stroke-linecap="round"/>`;
    if (s.dots) s.vals.forEach((v, i) => { if (isNum(v)) g += `<circle cx="${X(i).toFixed(1)}" cy="${Y(v).toFixed(1)}" r="2.6" fill="${(s.dotColor && s.dotColor(i)) || s.color}"/>`; });
  });
  g += `<g class="xh"></g>`;
  const svg = `<svg class="chart" viewBox="0 0 ${W} ${H}" role="img" aria-label="${esc(o.label || "折线图")}">${g}</svg>`;
  return wrapChart({kind: "line", group: o.group, W, H, L, R, T, B, n: labels.length, lo, hi, labels: o.tipLabels || labels, unit: o.unit || "",
    series: series.filter(s => s.name || !s.area).map(s => ({name: s.name || "", color: s.color, vals: s.vals, area: s.area, fmt: s.fmt || o.fmt, sparse: s.sparse}))}, svg);
}
function barChart(labels, stacks, o = {}) {
  const W = o.w || CW(), H = o.h || 170, L = 34, R = 8, T = 10, B = 22;
  const tot = labels.map((_, i) => stacks.reduce((a, s) => a + (isNum(s.vals[i]) ? s.vals[i] : 0), 0));
  const hi = (o.max || Math.max(...tot, 1)) * 1.08, n = labels.length, bw = (W - L - R) / n;
  const Y = v => T + (hi - v) / hi * (H - T - B), lstep = Math.max(1, Math.ceil(n / Math.floor((W - L - R) / 42)));
  let g = "";
  for (const v of niceTicks(0, hi, 3)) g += `<line x1="${L}" x2="${W - R}" y1="${Y(v).toFixed(1)}" y2="${Y(v).toFixed(1)}" stroke="var(--line)"/><text x="${L - 5}" y="${(Y(v) + 3).toFixed(1)}" text-anchor="end">${o.fmt ? o.fmt(v) : v}</text>`;
  labels.forEach((lb, i) => {
    let acc = 0; const x = L + i * bw + bw * 0.18, w = bw * 0.64;
    stacks.forEach(s => { const v = isNum(s.vals[i]) ? s.vals[i] : 0; if (v > 0) { g += `<rect x="${x.toFixed(1)}" y="${Y(acc + v).toFixed(1)}" width="${w.toFixed(1)}" height="${(Y(acc) - Y(acc + v)).toFixed(1)}" fill="${s.color}" rx="2"/>`; acc += v; } });
    if (i % lstep === 0) g += `<text x="${(x + w / 2).toFixed(1)}" y="${H - 6}" text-anchor="middle">${esc(lb)}</text>`;
  });
  g += `<g class="xh"></g>`;
  const svg = `<svg class="chart" viewBox="0 0 ${W} ${H}" role="img" aria-label="${esc(o.label || "柱状图")}">${g}</svg>`;
  return wrapChart({kind: "bar", W, H, L, R, T, B, n, labels: o.tipLabels || labels, total: o.total,
    series: stacks.map(s => ({name: s.name || "", color: s.color, vals: s.vals, fmt: s.fmt || o.tipFmt}))}, svg);
}
function scrubAt(w, clientX) {
  const c = CH[+w.dataset.ch]; if (!c) return;
  const svg = w.querySelector("svg"), r = svg.getBoundingClientRect(), sx = (clientX - r.left) / r.width * c.W, span = c.W - c.L - c.R;
  const i = c.kind === "bar" ? clamp(Math.floor((sx - c.L) / (span / c.n)), 0, c.n - 1) : clamp(Math.round((sx - c.L) / span * Math.max(c.n - 1, 1)), 0, c.n - 1);
  const targets = c.group ? [...document.querySelectorAll(".cw")].filter(o => (CH[+o.dataset.ch] || {}).group === c.group) : [w];
  targets.forEach(o => drawAt(o, i));
}
/* sparse series (e.g. CGM every 5 min on a seconds axis): nearest index with a value, within `sparse` slots */
function valIdx(s, i) {
  if (!s.vals || isNum(s.vals[i]) || !s.sparse) return i;
  for (let k = 1; k <= s.sparse; k++) { if (isNum(s.vals[i - k])) return i - k; if (isNum(s.vals[i + k])) return i + k; }
  return i;
}
function drawAt(w, i) {
  const c = CH[+w.dataset.ch]; if (!c || i >= c.n) return;
  const svg = w.querySelector("svg"), r = svg.getBoundingClientRect(), span = c.W - c.L - c.R;
  const x = c.kind === "bar" ? c.L + (i + 0.5) * span / c.n : c.L + i / Math.max(c.n - 1, 1) * span;
  let g = `<line x1="${x.toFixed(1)}" x2="${x.toFixed(1)}" y1="${c.T}" y2="${c.H - c.B}" stroke="var(--tx2)" stroke-width="1"/>`;
  if (c.kind === "line") c.series.forEach(s => { const j = valIdx(s, i), v = s.vals && s.vals[j], xj = c.L + j / Math.max(c.n - 1, 1) * span; if (isNum(v)) g += `<circle cx="${xj.toFixed(1)}" cy="${(c.T + (c.hi - v) / (c.hi - c.lo) * (c.H - c.T - c.B)).toFixed(1)}" r="4" fill="${s.color}" stroke="var(--card)" stroke-width="2"/>`; });
  svg.querySelector(".xh").innerHTML = g;
  const f = (s, v) => (s.fmt ? s.fmt(v) : tipNum(v)) + (c.unit ? " " + c.unit : "");
  const lines = c.series.map(s => {
    if (s.area) { const a = s.area[0][i], b = s.area[1][i]; return isNum(a) && isNum(b) ? `<div><i style="background:${s.color};opacity:.4"></i>${esc(s.name)} ${tipNum(a)}–${tipNum(b)}</div>` : ""; }
    const v = s.vals[valIdx(s, i)]; if (c.kind === "bar" && !(c.signed ? isNum(v) : v > 0)) return "";
    return `<div><i style="background:${s.color}"></i>${s.name ? esc(s.name) + " " : ""}<b>${isNum(v) ? f(s, v) : c.group ? "停顿" : "–"}</b></div>`;
  }).filter(Boolean);
  if (c.kind === "bar" && c.total) lines.push(`<div class="muted">${c.total(i)}</div>`);
  const tip = w.querySelector(".tip");
  tip.innerHTML = `<div class="tl">${esc(c.labels[i] || "")}</div>${lines.join("") || `<div class="muted">无数据</div>`}`;
  tip.hidden = false;
  const px = x / c.W * r.width, tw = tip.offsetWidth;
  tip.style.left = clamp(px - tw / 2, 0, Math.max(0, r.width - tw)) + "px";
}
function scrubEnd(w) { const c = CH[+w.dataset.ch] || {}; (c.group ? [...document.querySelectorAll(".cw")].filter(o => (CH[+o.dataset.ch] || {}).group === c.group) : [w]).forEach(o => { const x = o.querySelector(".xh"); if (x) x.innerHTML = ""; const t = o.querySelector(".tip"); if (t) t.hidden = true; }); }
function wireCharts(root) {
  root.querySelectorAll(".cw").forEach(w => {
    let touch = false, tm = 0;
    w.addEventListener("pointerdown", e => { clearTimeout(tm); touch = e.pointerType !== "mouse"; scrubAt(w, e.clientX); });
    w.addEventListener("pointermove", e => { if (e.pointerType === "mouse" || touch) scrubAt(w, e.clientX); });
    w.addEventListener("pointerleave", e => { if (e.pointerType === "mouse") scrubEnd(w); });
    w.addEventListener("pointerup", e => { if (e.pointerType !== "mouse") { touch = false; tm = setTimeout(() => scrubEnd(w), 1500); } });
    w.addEventListener("pointercancel", () => { touch = false; scrubEnd(w); });
  });
}
function zoneBars(zs) {
  const cols = ["var(--z0)", "var(--z1)", "var(--z2)", "var(--z3)", "var(--z4)", "var(--z5)"];
  const names = ["z0 <50%", "z1 50–60%", "z2 60–70%", "z3 70–80%", "z4 80–90%", "z5 >90%"];
  const total = zs.reduce((a, b) => a + (b || 0), 0) || 1, mx = Math.max(...zs, 1);
  return zs.map((s, i) => `<div style="display:grid;grid-template-columns:76px 1fr 70px;gap:8px;align-items:center;font-size:12px;margin:5px 0">
    <span class="sub">${names[i]}</span><div class="bar" style="height:10px;background:transparent"><div style="width:${(s / mx * 100).toFixed(1)}%;background:${cols[i]};border-radius:3px"></div></div>
    <span class="num" style="text-align:right">${dur(s)} <span class="muted">${Math.round(s / total * 100)}%</span></span></div>`).join("");
}
function tirBar(r) {
  const low = (r.tbr_70 || 0), high = (r.tar_180 || 0), inr = isNum(r.tir_70_180) ? r.tir_70_180 : Math.max(0, 100 - low - high);
  return `<div class="bar" role="img" aria-label="低于3.9 ${fx(low,1)}%，3.9到10.0 ${fx(inr,1)}%，高于10.0 ${fx(high,1)}%"><div style="width:${low}%;background:var(--low)"></div><div style="width:${inr}%;background:var(--inr)"></div><div style="width:${high}%;background:var(--high)"></div></div>
  <div class="legend"><span><i style="background:var(--low)"></i>低于 3.9：${fx(low, 1)}%</span><span><i style="background:var(--inr)"></i>3.9–10.0：${fx(inr, 1)}%</span><span><i style="background:var(--high)"></i>高于 10.0：${fx(high, 1)}%</span></div>`;
}

/* ---------- shared UI bits ---------- */
const skel = (n = 3) => Array.from({length: n}, () => `<div class="skel" style="margin-bottom:12px"></div>`).join("");
function staleBadge(date, today) {
  if (!date) return `<span class="badge b-soft">无数据</span>`;
  const d = daysBetween(date, today);
  if (d <= 1) return "";
  return `<span class="badge b-warn">过期 ${d} 天</span>`;
}
function errBox(e) {
  if (!e) return "";
  if (e.status === 0) return `<div class="banner bad">连不上中枢。检查 Mac mini 是否开机，稍后再试。</div>`;
  return `<div class="banner bad">读取失败（${esc(e.status)}${e.detail ? " · " + esc(e.detail) : ""}）</div>`;
}
function loginView(e) {
  const d = (e && e.detail) || "unauthorized", relogin = d === "unauthorized" || d === "access_jwt_expired";
  return `<div class="card" style="max-width:520px;margin:40px auto;text-align:center">
    <h2>${relogin ? "请先登录" : "这个账号没有权限"}</h2><p class="sub">${relogin
      ? (d === "access_jwt_expired" ? "登录已过期。" : "") + "请从 health.example.com 打开，用你的邮箱通过 Cloudflare Access 登录。"
      : "你登录的邮箱不在中枢的允许名单里（" + esc(d) + "）。换一个账号登录，或者在 Mac mini 上把邮箱加进 access-jwt.json。"}</p>
    <button class="btn" onclick="location.reload()">${relogin ? "重新登录" : "重新加载"}</button></div>`;
}
const latestWith = (rows, f) => { for (let i = rows.length - 1; i >= 0; i--) if (isNum(rows[i][f])) return rows[i]; return null; };

/* ---------- pages ---------- */
const pages = {};

/* Split the morning brief into its numbered sections ("**① 状态总结**" ...). */
function briefSections(text) {
  const out = []; let cur = null;
  for (const line of String(text || "").split(/\r?\n/)) {
    const m = line.match(/^\s*(?:#{1,6}\s*)?\**\s*([①②③④⑤⑥])\s*([^*]+?)\s*\**\s*$/);
    if (m) { cur = {no: m[1], title: m[2].trim(), body: []}; out.push(cur); continue; }
    if (cur) cur.body.push(line); else { if (!out.length || out[0].no) out.unshift({no: "", title: "", body: []}); out[0].body.push(line); }
  }
  return out.map(s => ({...s, body: s.body.join("\n").trim()})).filter(s => s.title || s.body);
}
const median = a => { const v = a.filter(isNum).sort((x, y) => x - y); if (!v.length) return null; const k = v.length >> 1; return v.length % 2 ? v[k] : (v[k - 1] + v[k]) / 2; };

/* Semantic levels used on the today page: good / mid / poor / none. Positions are relative to
   your own baselines (hub /analytics/baselines), not population norms and not a diagnosis. */
const LV = {good: {c: "var(--good)", t: "var(--good-t)"}, mid: {c: "var(--mid)", t: "var(--mid-t)"}, poor: {c: "var(--poor)", t: "var(--poor-t)"}, none: {c: "var(--line2)", t: "var(--tx3)"}, load: {c: "var(--ctl)", t: "var(--ctl-t)"}};

function bigRing(frac, lv, word, sub, label) {
  const r = 40, c = 2 * Math.PI * r, f = isNum(frac) ? clamp(frac, 0, 1) : 0, col = LV[lv].c;
  return `<div class="bring"><svg viewBox="0 0 100 100" role="img" aria-label="${esc(label)}：${esc(word)} ${esc(sub)}">
    <circle cx="50" cy="50" r="${r}" fill="none" stroke="var(--soft)" stroke-width="8"/>
    ${f > 0 ? `<circle cx="50" cy="50" r="${r}" fill="none" stroke="${col}" stroke-width="8" stroke-linecap="round" stroke-dasharray="${(f * c).toFixed(1)} ${c.toFixed(1)}" transform="rotate(-90 50 50)"/>` : ""}
    <text x="50" y="50" text-anchor="middle" style="font-size:17px;font-weight:600;fill:${LV[lv].t}">${esc(word)}</text>
    <text x="50" y="65" text-anchor="middle" style="font-size:10px;fill:var(--tx2)">${esc(sub)}</text></svg>
    <div class="blbl">${esc(label)}</div></div>`;
}
/* 28-day mini trend: grey line, the last 7 days drawn in the level colour, dashed line = your usual (median of the earlier days) */
function miniTrend(vals, lv, usual) {
  const W = 300, H = 54, n = vals.length, pts = vals.map((v, i) => [i, v]).filter(p => isNum(p[1]));
  if (pts.length < 3) return `<div class="muted" style="height:${H}px;display:flex;align-items:center">数据不足</div>`;
  const ys = pts.map(p => p[1]).concat(isNum(usual) ? [usual] : []), lo = Math.min(...ys), hi = Math.max(...ys), sp = (hi - lo) || 1;
  const X = i => 3 + i / Math.max(n - 1, 1) * (W - 6), Y = v => H - 5 - (v - lo) / sp * (H - 10);
  const path = from => { let d = "", pen = false; vals.forEach((v, i) => { if (i < from) return; if (isNum(v)) { d += (pen ? "L" : "M") + X(i).toFixed(1) + "," + Y(v).toFixed(1); pen = true; } }); return d; };
  const last = pts[pts.length - 1];
  return `<svg class="chart" viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" style="height:${H}px">
    ${isNum(usual) ? `<line x1="0" x2="${W}" y1="${Y(usual).toFixed(1)}" y2="${Y(usual).toFixed(1)}" stroke="var(--tx3)" stroke-dasharray="3 3" vector-effect="non-scaling-stroke"/>` : ""}
    <path d="${path(0)}" fill="none" stroke="var(--line2)" stroke-width="1.6" vector-effect="non-scaling-stroke" stroke-linejoin="round"/>
    <path d="${path(Math.max(0, n - 7))}" fill="none" stroke="${LV[lv].c}" stroke-width="2.4" vector-effect="non-scaling-stroke" stroke-linejoin="round" stroke-linecap="round"/>
    <circle cx="${X(last[0]).toFixed(1)}" cy="${Y(last[1]).toFixed(1)}" r="3" fill="${LV[lv].c}"/></svg>`;
}
const WD = "日一二三四五六";

const CMP = {hrv: ["HRV", "ms", 0], resting_hr: ["静息心率", "bpm", 0], respiration: ["呼吸率", "次/分", 1], sleep: ["睡眠时长", "h", 1], tsb: ["TSB", "", 0],
  duration: ["时长", "h", 1], stages: ["深睡+REM 占比", "%", 0], efficiency: ["睡眠效率", "%", 0], regularity: ["规律指数", "", 0], onset: ["入睡时间", "", 0],
  wrist_temperature: ["手腕温度", "°C", 1], trimp: ["TRIMP", "", 0]};
function scoreBreak(title, sc) {
  if (!sc) return "";
  const v = (c, x) => { const m = CMP[c.name] || [c.name, "", 1]; if (!isNum(x)) return "–"; return c.name === "stages" || c.name === "efficiency" ? fx(x * 100, 0) : c.name === "onset" ? clockMin(x) : fx(x, m[2]); };
  const rows = (sc.components || []).map(c => {
    if (c.name === "hrv" && c.source) c = {...c, label: c.source === "heartbeat_rmssd" ? "HRV（逐拍心跳·夜间 RMSSD）" : "HRV（Apple SDNN）"};
    if (c.name === "hrv_cv7" && c.display_only) return `<div class="muted">7 天 HRV 对数变异系数 ${isNum(c.value) ? fx(c.value, 1) + "%" : "–"} · 仅展示，不计权${c.from_previous_day ? " · 截至昨日" : ""}</div>`;
    const m = CMP[c.name] || [c.name, "", 1], ss = isNum(c.sub_score) ? c.sub_score : null;
    const col = ss == null ? "var(--z0)" : title === "负荷" ? "var(--ctl)" : ss >= 67 ? "var(--good)" : ss >= 34 ? "var(--mid)" : "var(--poor)";
    return `<div class="cmp"><div class="cn">${esc(m[0])}${c.from_previous_day ? ` <span class="badge b-soft">昨天</span>` : ""}</div>
      <div class="cv num">${v(c, c.value)}<span class="unit">${m[1]}</span>${isNum(c.baseline) ? `<span class="muted"> · 平时 ${v(c, c.baseline)}</span>` : ""}</div>
      <div class="bar" style="height:6px"><div style="width:${ss == null ? 0 : clamp(ss, 2, 100)}%;background:${col}"></div></div>
      <div class="muted num" style="text-align:right">${isNum(c.points) ? "+" + fx(c.points, 1) : ss != null ? fx(ss) : ""}</div></div>`; }).join("");
  return `<div class="lbl-s" style="margin-top:12px">${title} ${isNum(sc.value) ? fx(sc.value, title === "负荷" ? 1 : 0) : "–"}<span class="muted"> · 数据覆盖 ${isNum(sc.coverage) ? Math.round(sc.coverage * 100) + "%" : "–"}${sc.algorithm_version ? " · " + esc(sc.algorithm_version) : ""}</span></div>
    ${isNum(sc.value) ? "" : `<div class="muted">数据不够，暂不出分${sc.reason ? "（" + esc(sc.reason) + "）" : ""}。</div>`}${rows}
    ${(sc.components || []).some(c => c.name === "efficiency") ? `<div class="muted">睡眠效率偏高：Apple 不记录睡前躺在床上的时间，只算入睡后的清醒。</div>` : ""}
    ${(sc.missing || []).length ? `<div class="muted">还没有：${sc.missing.map(n => esc((CMP[n] || [n])[0])).join("、")}</div>` : ""}`;
}
function calibrationBadge(report, metric, score) {
  const pair = report?.metrics?.[metric]?.["0"];
  if (score?.algorithm_version !== "daily-scores-v2" || !pair || pair.n < 21 || !isNum(pair.rho)) return "";
  return `${pair.n} 天对照，ρ=${fx(pair.rho, 2)} · 未验证`;
}
pages.today = async () => {
  const requestedDay = todayStr();
  const [brief, daily, load, hrvB, rhrB, slB, st, glu, ses, ann, SC, CI, CAL, advice, energy, rides, bodyAlerts, bedtime, plan, tension] = await Promise.all([
    tryApi("coach/daily/latest"), tryApi("analytics/daily?days=35"), tryApi("analytics/training-load?days=42"),
    tryApi("analytics/baselines?metric=hrvSDNN&days=3"), tryApi("analytics/baselines?metric=restingHR&days=3"), tryApi("analytics/baselines?metric=sleepSecs&days=3"),
    tryApi("hub/status"), tryApi("analytics/glucose/readings?hours=24"), tryApi("analytics/sessions?days=7"), tryApi("knowledge/annotations?days=14"), tryApi("analytics/scores?days=14"), tryApi("checkin?days=1"), tryApi("analytics/calibration"),
    tryApi("coach/training-advice"), tryApi(`analytics/energy?date=${requestedDay}&v=30`),
    tryApi("analytics/sessions?days=365&sport=ride&limit=1"),
    tryApi("analytics/alerts?days=7"), tryApi("sleep/bedtime"), tryApi("training-plan"), tryApi(`analytics/tension?date=${requestedDay}`)]);
  const today = CI.today || requestedDay;
  const rows = (daily.items || []).slice().sort((a, b) => a.date_local < b.date_local ? -1 : 1);
  const L = (load.items || []).slice().sort((a, b) => a.date < b.date ? -1 : 1), lt = L[L.length - 1] || {};
  let h = `<div class="top"><h1>今天</h1><span class="muted">${mdCn(today)} · <button class="linkbtn" data-act="refresh">刷新</button></span></div>`;
  h += extras().alertBanner(bodyAlerts);
  h += trainingAdviceCard(advice, today);
  const savedFeel = (CI.items || []).find(x => x.date_local === today);
  const checkin = `<section class="card checkin-card" aria-labelledby="checkin-title"><div class="ct"><h2 id="checkin-title">今天感觉怎么样？</h2><span>${savedFeel ? "已保存，可修改" : ""}</span></div>${CI.__error ? errBox(CI.__error) : `<div class="feel-buttons" role="group" aria-label="今日主观感受">${[1,2,3,4,5].map(n => `<button type="button" class="btn" data-act="feel" data-v="${n}" data-date="${esc(today)}" aria-pressed="${!!savedFeel && savedFeel.feel === n}">${n}</button>`).join("")}</div><div class="muted">1 很差 · 5 很好</div><div class="muted" role="alert" data-checkin-error></div>`}${isNum(CAL?.checkin_days) ? `<div class="muted checkin-count">近 ${CAL.days} 天：已打 ${CAL.checkin_days} 天，需 ≥21 天（每项至少 21 个有效配对）。</div>` : ""}</section>`;

  // only problems get a banner
  let notices = daily.__error ? errBox(daily.__error) : "";
  const hk = st.data && st.data.healthkit_raw;
  if (hk && hk.latest_ingested_at) {
    const hours = (Date.now() - Date.parse(hk.latest_ingested_at.replace(" ", "T") + "Z")) / 3600000;
    if (hours > 24) notices += `<div class="banner warn">iPhone 已经 ${Math.round(hours / 24)} 天没上传数据，打开 HealthKit Bridge 点“立即同步”。</div>`;
  } else if (!st.__error) notices += `<div class="banner warn">还没收到 iPhone 的 HealthKit 数据。</div>`;
  if (st.environment === "staging") notices += `<div class="banner warn staging-note">测试环境：定时任务未启用</div>`;
  else if (st.overall && st.overall !== "ok") notices += `<a class="banner bad" href="#/status" style="display:block;text-decoration:none">后台任务有异常，点这里查看 ›</a>`;

  const hb = hrvB.latest || {}, rb = rhrB.latest || {}, sb = slB.latest || {};
  const hrvLv = {above: "good", within: "good", below: "poor"}[hb.state] || "none";
  const rhrLv = {below: "good", within: "good", above: "poor"}[rb.state] || "none";
  const slRow = latestWith(rows, "sleep_s"), slFresh = slRow && daysBetween(slRow.date_local, today) <= 1;
  const slH = slRow ? slRow.sleep_s / 3600 : null;
  const sleepLv = !slFresh ? "none" : slH >= 7 ? (sb.state === "below" ? "mid" : "good") : slH >= 6 ? "mid" : "poor";
  const scoreSet = (SC.items || []).find(r => r.date_local === today) || {};
  const {recovery: sR, sleep: sS, load: sL} = scoreSet;
  const scoreRing = (label, score, max, good, mid, digits = 0) => {
    const v = score?.value;
    if (!isNum(v)) return bigRing(null, "none", "–", "暂无分数", label);
    const lv = max === 21 ? "load" : v >= good ? "good" : v >= mid ? "mid" : "poor";
    const note = max === 21 ? v < 7 ? "轻" : v < 14 ? "中等" : v < 18 ? "高" : "很高" : {good:"良好", mid:"一般", poor:"偏低"}[lv];
    return bigRing(v / max, lv, fx(v, digits), note, label);
  };
  const explain = (sR || sS || sL) ? `<details class="more"><summary>分数怎么来的</summary>
      <div class="muted" style="margin:6px 0 2px">中枢的自定义算法，未校准。恢复和睡眠 0–100，负荷 0–21。${sR?.algorithm_version === "daily-scores-v2" ? "HRV 使用 7 天窗口，与窗口之前的 28 天相比。" : ""}</div>
      ${isNum(CAL?.checkin_days) ? `<div class="muted">比较存储的每日 v2 分数，不代表当晚实时快照。</div>` : ""}
      ${scoreBreak("恢复", sR)}${scoreBreak("睡眠", sS)}${scoreBreak("负荷", sL)}</details>`
    : "";
  const comparison = [["恢复", "recovery", sR], ["睡眠", "sleep", sS], ["负荷", "load", sL]].map(([label, key, score]) => {
    const badge = calibrationBadge(CAL, key, score);
    return badge ? `${label} · ${badge}` : "";
  });
  h += `<section class="card status today-scores" aria-labelledby="scores-title"><h2 id="scores-title">今日分数</h2>
    <div class="brings">${scoreRing("恢复", sR, 100, 67, 34)}${scoreRing("睡眠", sS, 100, 80, 60)}${scoreRing("负荷", sL, 21, 0, 0, 1)}</div>
    ${comparison.some(Boolean) ? `<div class="brings muted">${comparison.map(text => `<span>${text}</span>`).join("")}</div>` : ""}
    ${[sR, sS, sL].some(s => isNum(s?.value)) ? `<p class="muted">自定义算法 · 未校准${sR?.reason === "inputs_from_previous_day" ? " · 恢复分使用了昨日的心率和 HRV" : ""}</p>` : ""}
    ${explain}</section>`;
  h += energyCard(energy, today) + extras().tensionCard(tension) + checkin + latestRideCard(rides) + weeklyTargetCard(advice, today, plan) + extras().bedtimeCard(bedtime);

  if (notices) h += `<div class="today-notices">${notices}</div>`;
  if (brief?.content) {
    // A delivered brief is a snapshot, not a second live decision engine.
    const sections = briefSections(brief.content);
    h += `<details class="card rawbox"><summary>晨间简报存档${brief.report_date ? ` · ${esc(brief.report_date)}` : ""}</summary><p class="muted">此简报为生成时的记录，最新训练建议见页面顶部。</p>${sections.map(s => `${s.title ? `<h4>${esc(s.title)}</h4>` : ""}<div class="md">${md(s.body)}</div>`).join("")}</details>`;
  }

  // 3. four-week trends
  const last28 = rows.slice(-28);
  const trendCard = (label, field, fmt, unit, lv, note, extra = "") => {
    const r = latestWith(last28, field), vals = last28.map(x => x[field]);
    const recent = vals.slice(-7).filter(isNum), earlier = vals.slice(0, -7);
    const usual = median(earlier), avg7 = recent.length ? recent.reduce((a, b) => a + b, 0) / recent.length : null;
    const diff = isNum(avg7) && isNum(usual) && usual ? (avg7 - usual) / usual * 100 : null;
    return `<a class="card tight trend" href="#/trends"><div class="ct"><span>${label}</span>${lv !== "none" ? `<span class="badge lvb-${lv}">${note}</span>` : ""}</div>
      <div><span class="mid">${r ? fmt(r[field]) : "–"}</span><span class="unit">${unit}</span>${r && daysBetween(r.date_local, today) > 1 ? ` <span class="badge b-warn">${daysBetween(r.date_local, today)} 天前</span>` : ""}</div>
      ${miniTrend(vals, lv === "none" ? "good" : lv, usual)}
      <div class="muted">${isNum(diff) ? `近 7 天平均 ${fmt(avg7)}，比平时${Math.abs(diff) < 1 ? "持平" : (diff > 0 ? "高 " : "低 ") + Math.abs(diff).toFixed(0) + "%"}` : "虚线 = 平时"}</div>${extra}</a>`;
  };
  h += `<div class="sec">最近 4 周 <span class="muted">· 彩色是近 7 天，虚线是你平时的水平</span></div><div class="grid3">
    ${trendCard("HRV", "hrv_sdnn_ms", v => fx(v), "ms", hrvLv, {good: hb.state === "above" ? "高于平时" : "正常", poor: "低于平时"}[hrvLv])}
    ${trendCard("静息心率", "resting_hr", v => fx(v), "bpm", rhrLv, {good: "正常", poor: "高于平时"}[rhrLv])}
    ${trendCard("睡眠", "sleep_s", hm, "", sleepLv, {good: "充足", mid: "略少", poor: "不足"}[sleepLv], (() => { const r = latestWith(last28, "sleep_s"); if (!r) return "";
      const bits = [isNum(r.sleep_onset_min) ? `入睡 ${clockMin(r.sleep_onset_min)}` : "", isNum(r.sleep_offset_min) ? `醒来 ${clockMin(r.sleep_offset_min)}` : "", isNum(r.sleep_sri) ? `规律指数 ${fx(r.sleep_sri)}` : ""].filter(Boolean);
      const hr = isNum(r.sleeping_hr) ? `睡眠心率 ${fx(r.sleeping_hr)}${isNum(r.sleeping_hr_min) ? " / 最低 " + fx(r.sleeping_hr_min) : ""} bpm` : "";
      return `<div class="sleepx">${bits.length ? `<div>${bits.join(" · ")}</div>` : ""}${hr ? `<div>${hr}</div>` : ""}</div>`; })())}
  </div>`;

  // 4. this week's training load, day by day
  const days7 = Array.from({length: 7}, (_, k) => mdAgo(today, 6 - k)), byDate = Object.fromEntries(rows.map(r => [r.date_local, r]));
  const trimp = days7.map(d => byDate[d]?.trimp).map(v => isNum(v) ? v : null), wk = trimp.some(isNum) ? trimp.reduce((a, b) => a + (b ?? 0), 0) : null;
  const sess7 = (ses.items || []), durWk = sess7.reduce((a, s) => a + (s.duration_s || 0), 0);
  const usualWk = isNum(lt.ctl) ? lt.ctl * 7 : null, ratio = usualWk && trimp.every(isNum) ? wk / usualWk : null;
  const wkLv = ratio == null ? "none" : ratio > 1.5 ? "poor" : ratio > 1.2 || ratio < 0.6 ? "mid" : "good";
  h += `<div class="sec">近 7 天训练</div><div class="card"><div class="kv" style="grid-template-columns:repeat(3,1fr)">
      <div><div class="k">次数</div><div class="v">${ses.__error ? "–" : sess7.length}</div></div><div><div class="k">时长</div><div class="v">${durWk ? hm(durWk) : "–"}</div></div>
      <div><div class="k">负荷 TRIMP</div><div class="v">${fx(wk)}${ratio != null ? ` <span class="badge lvb-${wkLv}">平时的 ${Math.round(ratio * 100)}%</span>` : ""}</div></div></div>
    ${barChart(days7.map(d => (d === today ? "今" : WD[new Date(d + "T00:00:00").getDay()])), [{vals: trimp, color: "var(--ctl)", name: "负荷"}], {h: 120, label: "近 7 天每日负荷", tipLabels: days7.map(mdCn), tipFmt: v => fx(v)})}
    <div class="muted">“平时”= 你 42 天体能（CTL）× 7，大约是你一周的常规负荷。</div></div>`;

  // 5. glucose: current value + 24 h curve + time in range
  const gRow = latestWith(rows, "glucose_mean");
  const silent = (glu && !glu.__error && glu.stale_sources) || [];
  if ((glu && !glu.__error && glu.latest) || gRow || silent.length) {
    h += `<div class="sec">血糖</div><div class="card">`;
    h += silent.map(s => `<p class="glu-stale"><span class="badge b-warn">${esc(s.message)}</span></p>`).join("");
    if (glu && !glu.__error && glu.latest) {
      const t = glu.latest.trend_mg_dl_per_min, arrow = !isNum(t) ? "" : t > 2 ? "↑↑" : t > 1 ? "↑" : t > 0.5 ? "↗" : t < -2 ? "↓↓" : t < -1 ? "↓" : t < -0.5 ? "↘" : "→";
      const items = glu.items || [], late = glu.latest.age_minutes > 90, v = glu.latest.mg_dl;
      const gl = !isNum(v) ? "none" : v < 70 ? "poor" : v > 180 ? "mid" : "good";
      // 5-minute slots on a real time axis, so that a disconnection shows as a hole
      const stamps = items.map(r => new Date(r.t).getTime()), first = stamps[0] || 0, slots = items.length ? Math.round((stamps[stamps.length - 1] - first) / 3e5) + 1 : 0;
      const line = Array(slots).fill(null); items.forEach((r, i) => { line[Math.round((stamps[i] - first) / 3e5)] = mmol(r.mg_dl); });
      const tl = line.map((_, i) => { const d = new Date(first + i * 3e5); return `${pad(d.getHours())}:${pad(d.getMinutes())}`; });
      const holes = stamps.slice(1).map((b, i) => ({a: stamps[i], b, kind: b - stamps[i] > 12e5 ? "missing" : b - stamps[i] > 45e4 ? "interpolated" : ""})).filter(g => g.kind);
      const clock = ms => { const d = new Date(ms); return `${pad(d.getHours())}:${pad(d.getMinutes())}`; };
      h += `<div class="glu"><span class="big" style="color:${LV[gl].t}">${gfx(v)}</span><span class="unit">mmol/L</span><span class="arrow">${arrow}</span>
        <span class="${late ? "badge b-warn" : "muted"}">${ago(glu.latest.age_minutes)}</span>${glu.latest.sensor_start ? ` <span class="badge b-soft">传感器刚启动</span>` : ""}</div>
        ${lineChart(tl, [{vals: line, color: "var(--glu)", name: "血糖", fmt: G1, bridge: 1, interp: 3, sparse: 1}], {h: 120, min: 3.3, max: 11.1, unit: "mmol/L", tipLabels: tl, bands: [{from: 3.9, to: 10, color: "var(--inr)", op: 0.1}], label: "24 小时血糖"})}${gapNote(holes, g => `${clock(g.a)}–${clock(g.b)}`)}`;
    }
    if (gRow) h += `<div style="margin-top:8px">${tirBar(gRow)}</div><div class="muted" style="margin-top:2px">${gRow.date_local === today ? "今天" : mdCn(gRow.date_local)}的时间占比，平均 ${gfx(gRow.glucose_mean)} mmol/L。只描述分布，不做诊断。</div>`;
    h += `</div>`;
  }

  // 6. most recent sessions, events, quick log
  const recent = (ses.items || []).slice().sort((a, b) => a.start_time_utc < b.start_time_utc ? 1 : -1).filter(s => daysBetween(s.date_local, today) <= 1).slice(0, 3);
  if (recent.length) {
    h += `<div class="sec">最近训练</div><div class="card">` + recent.map(s => `<a class="row" href="#/training/${s.activity_id}"><div class="l"><div class="t1">${s.date_local === today ? "今天" : "昨天"} · ${SPORT[s.sport] || esc(s.sport)} ${dur(s.duration_s)}${s.distance_m ? " · " + km(s.distance_m) : ""}</div>
      <div class="t2">${[isNum(s.avg_hr) ? `心率 ${fx(s.avg_hr)}` : "", isNum(s.np_w) ? `NP ${fx(s.np_w)} W` : "", isNum(s.trimp_banister) ? `负荷 ${fx(s.trimp_banister)}` : ""].filter(Boolean).join(" · ")}</div></div><span class="muted">›</span></a>`).join("") + `</div>`;
  }
  const recentAnn = (ann.items || []).filter(a => (a.date_end || a.date_start) >= mdAgo(today, 7)).sort((a, b) => a.date_start < b.date_start ? 1 : -1);
  if (recentAnn.length) h += `<div class="sec">最近的事件</div><div class="card">${recentAnn.map(a => annRow(a, today)).join("")}</div>`;

  // 7. raw numbers, folded
  const raw = (label, field, fmt, unit) => { const r = latestWith(rows, field); return `<div><div class="k">${label}</div><div class="v">${r ? fmt(r[field]) + `<span class="unit">${unit}</span>` : "–"}</div><div class="muted">${r ? mdCn(r.date_local) + " · " + esc(srcName((r.sources || {})[field])) : "无数据"}</div></div>`; };
  h += `<details class="card rawbox" style="margin-top:12px"><summary>更多数据和来源</summary><div class="kv" style="margin-top:10px">
    ${raw("步数", "steps", v => Math.round(v).toLocaleString(), "")}${raw("血氧", "spo2_pct", v => fx(v, 1), "%")}${raw("睡眠心率", "sleeping_hr", v => fx(v), "bpm")}${raw("深睡", "sleep_deep_s", hm, "")}${raw("REM", "sleep_rem_s", hm, "")}${raw("活动能量", "active_kcal", v => fx(v), "kcal")}
    <div><div class="k">CTL 体能</div><div class="v">${fx(lt.ctl)}</div></div><div><div class="k">ATL 疲劳</div><div class="v">${fx(lt.atl)}</div></div></div>
    ${lineChart(L.map(r => md2(r.date)), [{vals: L.map(r => r.ctl), color: "var(--ctl)", name: "CTL 体能"}, {vals: L.map(r => r.atl), color: "var(--atl)", width: 1.5, name: "ATL 疲劳"}], {h: 130, label: "42 天 CTL 和 ATL", tipLabels: L.map(r => mdCn(r.date))})}</details>`;
  h += `<div style="margin-top:12px"></div>` + quickAnnCard("今天有什么特别的？");
  return h;
};

const trainingModes = {conservative:"保守", standard:"标准", aggressive:"进取"};
const brakeReasons = new Map([
  ["hrv_7d_below_baseline_minus_swc_2d", "HRV 连续两天低于个人阈值"],
  ["resting_hr_5bpm_above_baseline_2d", "静息心率连续两天高于基线至少 5 bpm"],
  ["sleep_below_6h_2nights", "连续两晚睡眠不足 6 小时"],
  ["checkin_at_or_below_2_2d", "连续两天打卡不超过 2 分"], ["illness", "记录了生病"], ["injury", "记录了受伤"], ["body_alert_warning", "身体异常预警为警示级别"]
]);
const hasText = v => typeof v === "string" && !!v.trim();
const nonnegative = v => isNum(v) && v >= 0;
function todayAdvice(response, today) {
  const a = response?.advice;
  return response?.contract_version === "coach-training-advice-v1" &&
    ["hold", "rest", "recovery", "train"].includes(a?.decision) &&
    (!a.date || a.date === today) && hasText(a.plan) ? a : null;
}
function trainingAdviceCard(response, today, settings = null) {
  const a = todayAdvice(response, today);
  const reasons = Array.isArray(a?.brake_reasons) ? a.brake_reasons.map(k => brakeReasons.get(k)).filter(Boolean) : [];
  const mode = Object.hasOwn(trainingModes, settings?.training_aggressiveness) ? settings.training_aggressiveness : "";
  const duration = nonnegative(a?.duration_min) ? `${fx(a.duration_min, Number.isInteger(a.duration_min) ? 0 : 1)} 分钟` : "未提供";
  return `<section class="card training-advice" aria-labelledby="training-advice-title"><div class="ct"><h2 id="training-advice-title">今日训练建议</h2><span class="badge b-soft">候选 · 未验证</span></div>
    ${a ? `<p class="advice-summary">${esc(a.plan)}</p><dl class="home-metrics"><div><dt>建议日期</dt><dd>${a.date ? esc(a.date) : "未提供"}</dd></div><div><dt>建议时长</dt><dd>${duration}</dd></div><div><dt>强度区间</dt><dd>${hasText(a.target_zone) ? esc(a.target_zone) : "未提供"}</dd></div></dl>` : `<p class="empty">暂无可用建议。</p>`}
    ${reasons.length ? `<ul class="advice-reasons">${reasons.map(text => `<li>${text}</li>`).join("")}</ul>` : ""}
    ${settings === null ? "" : `<label class="setting-line"><span>训练积极度</span><select data-act="training-setting" data-saved="${mode}" aria-label="训练积极度" ${mode ? "" : "disabled"}>${mode ? "" : '<option value="">暂不可用</option>'}${Object.entries(trainingModes).map(([key, label]) => `<option value="${key}"${key === mode ? " selected" : ""}>${label}</option>`).join("")}</select></label><p class="muted" data-training-setting-error role="alert"></p><p class="muted">积极度决定周目标的增幅和上限；刹车条件优先。</p>`}
  </section>`;
}

const hkClock = new Intl.DateTimeFormat("en-GB", {timeZone:"Asia/Hong_Kong", hour:"2-digit", minute:"2-digit", hourCycle:"h23"});
const energyTime = t => typeof t === "string" && Number.isFinite(Date.parse(t)) ? hkClock.format(new Date(t)) : "";
function energyFreshness(data, now = Date.now()) {
  const epoch = typeof data?.as_of === "string" ? Date.parse(data.as_of) : NaN;
  const age = Number.isFinite(epoch) ? (now - epoch) / 60000 : NaN;
  const valid = Number.isFinite(age) && age >= 0;
  const mins = valid ? Math.floor(age) : null;
  return {fresh: valid && age <= 180, age: mins, time: valid ? energyTime(data.as_of) : ""};
}
function energyReading(data, today) {
  const freshness = energyFreshness(data);
  const value = data?.date_local === today && nonnegative(data.current_value) && data.current_value <= 100 ? fx(data.current_value) : "";
  if (value && freshness.fresh) return `<div class="energy-reading"><strong class="big">${value}</strong><span class="unit">/ 100</span><span class="muted">截至 ${freshness.time}，距今 ${freshness.age} 分钟（香港时间）</span></div>`;
  if (freshness.time) return `<div class="energy-reading"><strong class="big">数据未同步</strong><span class="muted">最近读数截至 ${freshness.time}，距今 ${freshness.age} 分钟（香港时间）</span></div>`;
  return `<p class="empty">暂无最新电量估算 · 数据未同步。</p>`;
}
function energyCard(data, today) {
  const available = data?.date_local === today;
  const freshness = energyFreshness(data);
  const estimate = available && freshness.fresh && nonnegative(data.current_value) && data.current_value <= 100;
  // Energy responses can omit bins without any support. Reinsert null bins for the chart only.
  const step = available && [5, 15, 60].includes(data.step_min) ? data.step_min : 0;
  const midnight = Date.parse(`${today}T00:00:00+08:00`), bins = step ? Array(1440 / step).fill(null) : [];
  for (const p of (step && Array.isArray(data.series) ? data.series : [])) {
    const slot = (Date.parse(p.time) - midnight) / (step * 60000);
    if (Number.isInteger(slot) && slot >= 0 && slot < bins.length && nonnegative(p.value) && p.value <= 100) bins[slot] = p.value;
  }
  const chart = bins.some(isNum) ? lineChart(bins.map((_, i) => clockMin(i * step)), [{vals:bins, color:"var(--ctl)", name:"电量", dots:step >= 15, bridge:step === 5 ? 3 : 0}], {h:112, min:0, max:100, xEvery:360 / step, label:"今日电量曲线"}) : `<p class="empty">暂无可绘制的电量曲线。</p>`;
  const events = (available && Array.isArray(data.events) ? data.events : []).filter(e => isNum(e.delta) && e.delta < 0)
    .sort((a, b) => a.delta - b.delta).slice(0, 3);
  const ratio = data?.coverage?.ratio;
  const b = data?.breakdown || {};
  const stressName = hasText(data?.tension_name) ? data.tension_name : "压力";
  const signed = v => `${v < 0 ? "−" : "+"}${fx(Math.abs(v), 1)}`;
  const parts = [["睡眠充电", b.sleep], ["训练", b.exercise], [stressName, b.tension], ["休息回升", b.rest]].filter(([, v]) => isNum(v))
    .map(([label, v]) => `<div><dt>${esc(label)}</dt><dd>${label === "训练" || label === stressName ? (v ? signed(v) : "−0.0") : signed(v)}</dd></div>`).join("");
  // what the 5..100 bounds and the wake-up estimate changed, so that the four figures plus these match the curve
  const other = [["上下限裁剪", b.clipping], ["起床值校准", b.wake_anchor]].filter(([, v]) => isNum(v) && Math.abs(v) >= .05)
    .map(([label, v]) => `${label} ${signed(v)}`).join(" · ");
  const revision = typeof data?.revision === "string" ? data.revision : "";
  return `<section class="card energy-card" data-energy-date="${esc(today)}" data-energy-revision="${esc(revision)}" data-energy-as-of="${esc(data?.as_of || "")}" data-energy-value="${esc(data?.current_value ?? "")}" aria-labelledby="energy-title"><div class="ct"><h2 id="energy-title">电量</h2><span class="badge b-soft">估算 · 未验证</span></div>
    <div data-energy-reading>${energyReading(data, today)}</div>${chart}
    ${estimate ? `<p class="muted">${nonnegative(ratio) && ratio <= 1 ? `今日覆盖 ${fx(ratio * 100)}% · ` : ""}仅根据已有的数据估算，超过 15 分钟的缺样不连线。</p>` : ""}
    ${available && parts ? `<dl class="home-metrics energy-breakdown">${parts}</dl>` : ""}${available && other ? `<p class="muted">另计：${other}</p>` : ""}${available && hasText(data.drain_note) ? `<p class="energy-note">${esc(data.drain_note)}</p>` : ""}
    ${events.length ? `<h3>主要扣减事件</h3><ul class="energy-events">${events.map(e => `<li>${energyTime(e.time)} ${Object.hasOwn(SPORT, e.sport) ? SPORT[e.sport] : "运动"} <strong>−${fx(-e.delta, 1)}</strong></li>`).join("")}</ul>` : ""}</section>`;
}

const validActivity = id => /^\d+$/.test(String(id)) && Number(id) > 0;
function latestRideCard(rides) {
  const r = rides?.items?.[0];
  const meta = r && [r.date_local, isNum(r.duration_s) ? dur(r.duration_s) : "", km(r.distance_m)].filter(Boolean).map(s => s.replace(" ", "\u00a0")).join(" · ");
  return `<section class="card latest-ride" aria-labelledby="latest-ride-title"><h2 id="latest-ride-title">最近骑行</h2>
    ${validActivity(r?.activity_id) ? `<a class="row" href="#/training/${r.activity_id}"><span>${esc(meta)}</span><span class="muted">骑行详情 ›</span></a><div data-ride-map="preview" data-activity-id="${r.activity_id}"><p class="empty">骑行轨迹暂不可用。</p></div>` :
    `<p class="empty">${rides?.__error ? "骑行记录暂不可用。" : "最近一年没有骑行记录。"}</p>`}</section>`;
}

function weeklyTargetCard(response, today, plan = null) {
  const week = plan?.summary?.weeks?.[0];
  const a = isNum(week?.target_trimp) ? {unit: "TRIMP", weekly_target: week.target_trimp, completed: week.done_trimp} : todayAdvice(response, today);
  const unit = hasText(a?.unit) ? a.unit : null;
  const target = unit && nonnegative(a?.weekly_target) ? a.weekly_target : null;
  const completed = unit && (unit === "ΔCTL" ? isNum(a?.completed) : nonnegative(a?.completed)) ? a.completed : null;
  const amount = v => `${fx(v, Number.isInteger(v) ? 0 : 1)} ${esc(unit)}`;
  // The P3 candidate exposes CTL growth, not a weekly load target. Never compare it with TRIMP.
  return `<section class="card weekly-target" aria-labelledby="weekly-target-title"><h2 id="weekly-target-title">本周负荷进度</h2>
    <dl class="home-metrics"><div><dt>周目标</dt><dd>${target === null ? "暂无周目标" : amount(target)}</dd></div><div><dt>已完成</dt><dd>${completed === null ? "暂无完成负荷" : amount(completed)}</dd></div></dl>
    ${target > 0 && completed !== null ? `<progress max="${target}" value="${Math.max(0, Math.min(completed, target))}" aria-labelledby="weekly-target-title"></progress>` : ""}</section>`;
}

pages.training = async (arg) => {
  if (arg) return trainingDetail(arg);
  const sport = sessionStorage.getItem("phh.sport") || "";
  const [d, advice, settings, plan] = await Promise.all([api(`analytics/sessions?days=90${sport ? "&sport=" + sport : ""}`), tryApi("coach/training-advice"), tryApi("coach/training-settings"), tryApi("training-plan")]);
  const items = (d.items || []).slice().sort((a, b) => a.start_time_utc < b.start_time_utc ? 1 : -1);
  try { sessionStorage.setItem("phh.sessions", JSON.stringify(items.slice(0, 300))); sessionStorage.setItem("phh.hrmax", String((d.params || {}).hr_max || "")); } catch (e) {}
  let h = `<div class="top"><h1>训练</h1><span class="muted">最近 90 天 · ${items.length} 次</span></div>${trainingAdviceCard(advice, todayStr(), settings || {})}${extras().planCard(plan)}
    <div class="chips" style="margin-bottom:12px">${[["", "全部"], ["ride", "骑行"], ["run", "跑步"], ["swim", "游泳"], ["walk", "步行"], ["strength", "力量"]].map(([k, v]) => `<button class="chip ${k === sport ? "on" : ""}" data-act="sport" data-v="${k}">${v}</button>`).join("")}</div><div class="card">`;
  if (!items.length) h += `<div class="empty">这段时间没有运动记录。</div>`;
  h += items.map(s => `<a class="row" href="#/training/${s.activity_id}"><div class="l"><div class="t1">${mdCn(s.date_local)} · ${SPORT[s.sport] || esc(s.sport)} <span class="muted">${dur(s.duration_s)} ${km(s.distance_m)}</span></div>
    <div class="t2">${[isNum(s.np_w) ? `NP ${fx(s.np_w)} W` : "", isNum(s.avg_hr) ? `心率 ${fx(s.avg_hr)}` : "", isNum(s.trimp_banister) ? `TRIMP ${fx(s.trimp_banister)}` : ""].filter(Boolean).join(" · ")}</div></div><span class="muted">›</span></a>`).join("");
  return h + `</div>`;
};
async function trainingDetail(id) {
  let list = []; try { list = JSON.parse(sessionStorage.getItem("phh.sessions") || "[]"); } catch (e) {}
  let s = list.find(x => String(x.activity_id) === String(id));
  let hrMax = +(sessionStorage.getItem("phh.hrmax") || 0);
  const streamsP = tryApi(`analytics/sessions/${encodeURIComponent(id)}/streams?points=${clamp(Math.round(CW() / 1.2), 200, 900)}`);
  if (!s || !hrMax) { const d = await api("analytics/sessions?days=365"); hrMax = (d.params || {}).hr_max || hrMax; if (!s) s = (d.items || []).find(x => String(x.activity_id) === String(id)); }
  if (!s) return `<a class="back" href="#/training">‹ 训练</a><div class="card" style="margin-top:12px"><div class="empty">找不到这次运动（只能查看最近一年）。</div></div>`;
  const st = await streamsP;
  const zs = s.zone_s || [], mmp = s.mmp || {};
  const kv = (k, v, u = "") => `<div><div class="k">${k}</div><div class="v">${v}<span class="unit">${u}</span></div></div>`;
  let h = `<a class="back" href="#/training">‹ 训练</a><div class="top"><h1>${mdCn(s.date_local)} ${SPORT[s.sport] || esc(s.sport)}</h1><span class="muted">${[dur(s.duration_s), km(s.distance_m)].filter(Boolean).join(" · ")}</span></div>`;
  h += `<div class="card"><div class="kv">${kv("平均心率", fx(s.avg_hr), "bpm")}${isNum(s.np_w) ? kv("NP", fx(s.np_w), "W") : isNum(s.avg_power_w) ? kv("平均功率", fx(s.avg_power_w), "W") : ""}${kv("负荷 TRIMP", fx(s.trimp_banister))}${isNum(s.elevation_gain_m) ? kv("爬升", fx(s.elevation_gain_m), "m") : ""}</div></div>`;
  if (s.sport === "ride" && validActivity(id)) h += `<section class="card"><h2>路线</h2><div data-ride-map data-activity-id="${esc(id)}"><p class="empty">骑行轨迹暂不可用。</p></div></section>`;

  if (s.sport === "ride" && validActivity(id)) {
    const [fuel, track] = await Promise.all([tryApi(`rides/${id}/glucose`), tryApi(`activities/${id}/track`)]);
    const temps = track?.route_id ? await tryApi(`route-temperature/${encodeURIComponent(track.route_id)}`) : null;
    h += extras().ridePanel(fuel) + extras().temperatureCard(temps);
  }

  // time series: one chart per signal, x aligned, crosshair shared (scrub one, all follow)
  const t = st.t || [], clock = sec => { const hh = Math.floor(sec / 3600), mm = Math.floor(sec % 3600 / 60), ss = Math.floor(sec % 60); return hh ? `${hh}:${pad(mm)}:${pad(ss)}` : `${mm}:${pad(ss)}`; };
  const xl = t.map(sec => { const hh = Math.floor(sec / 3600), mm = Math.floor(sec % 3600 / 60); return `${hh}:${pad(mm)}`; }), tl = t.map(clock);
  const bridge = st.step_s ? Math.max(1, Math.floor(60 / st.step_s)) : 1;
  const has = k => (st[k] || []).some(isNum);
  if (!st.__error && t.length && (has("hr") || has("power") || has("speed_kmh"))) {
    const zoneBands = hrMax ? [[0.6, 0.7, "var(--z2)"], [0.7, 0.8, "var(--z3)"], [0.8, 0.9, "var(--z4)"], [0.9, 1.05, "var(--z5)"]].map(([a, b, c]) => ({from: a * hrMax, to: b * hrMax, color: c, op: 0.07})) : [];
    h += `<div class="card"><div class="ct"><span>过程</span><span>按住横向拖动查看</span></div>`;
    if (has("hr")) h += `<div class="lbl-s" style="color:var(--z5)">心率</div>` + lineChart(xl, [{vals: st.hr, color: "var(--z5)", width: 1.4, name: "心率", bridge}], {h: 130, unit: "bpm", tipLabels: tl, group: "s", bands: zoneBands, label: "心率曲线"});
    if (has("power")) h += `<div class="lbl-s" style="color:var(--load-t)">功率</div>` + lineChart(xl, [{vals: st.power, color: "var(--load)", width: 1.2, name: "功率", bridge}], {h: 130, min: 0, unit: "W", tipLabels: tl, group: "s", label: "功率曲线"});
    if (has("speed_kmh")) h += `<div class="lbl-s" style="color:var(--ctl-t)">速度</div>` + lineChart(xl, [{vals: st.speed_kmh, color: "var(--ctl)", width: 1.2, name: "速度", bridge, fmt: v => v.toFixed(1)}], {h: 110, min: 0, unit: "km/h", tipLabels: tl, group: "s", label: "速度曲线"});
    const gs = st.glucose_summary;
    if (gs && has("glucose")) {
      const mins = sec => `第 ${Math.round(sec / 60)} 分钟`;
      h += `<div class="lbl-s" style="color:var(--glu-t)">血糖</div>` + lineChart(xl, [{vals: gArr(st.glucose), color: "var(--glu)", width: 1.6, name: "血糖", fmt: G1, bridge: Math.ceil(450 / st.step_s), interp: Math.ceil(1200 / st.step_s), sparse: Math.ceil(450 / st.step_s), dots: st.glucose.filter(isNum).length <= 40}], {h: 120, min: 3.3, max: 10, unit: "mmol/L", tipLabels: tl, group: "s", bands: [{from: 3.9, to: 10, color: "var(--inr)", op: 0.08}], label: "运动中血糖"});
      h += `<div class="glusum">${isNum(gs.pre_30min_mean) ? `<span>运动前 30 分钟<b>${gfx(gs.pre_30min_mean)}</b></span>` : ""}<span>开始<b>${gfx(gs.start)}</b></span><span>最低<b>${gfx(gs.min_during)}</b><i>${mins(gs.min_during_at_s)}</i></span><span>结束<b>${gfx(gs.end)}</b></span>${isNum(gs.post_2h_min) ? `<span>之后 2 小时最低<b>${gfx(gs.post_2h_min)}</b><i>结束后 ${Math.round(gs.post_2h_min_after_s / 60)} 分钟</i></span>` : ""}</div>
        ${gapNote(st.glucose_gaps, g => `第 ${Math.round(g.from_s / 60)}–${Math.round(g.to_s / 60)} 分钟`)}<div class="muted" style="margin-bottom:6px">单位 mmol/L · ${esc(srcName("healthkit:" + (gs.source || "")))}${gs.sensor_start ? " · 传感器刚启动，读数可能偏差" : ""} · 只描述变化，不做诊断。</div>`;
    }
    h += `<div class="muted">横轴是从开始算起的时间；每个点是 ${st.step_s} 秒的平均值，超过 1 分钟的停顿会断开。心率图的底色是心率区间。</div></div>`;
  } else if (st.reason === "no_streams" || (!st.__error && !t.length)) h += `<div class="card"><div class="empty">这次没有逐秒数据，只有汇总值。</div></div>`;

  h += `<div class="card"><h2>心率区间</h2>${zs.length ? zoneBars(zs) : `<div class="empty">这次没有心率数据流。</div>`}<div class="muted">按最大心率 ${fx(hrMax)} bpm 的百分比分区。</div></div>`;
  const hasP = isNum(s.np_w) || isNum(s.avg_power_w);
  if (hasP || isNum(s.efficiency_factor)) {
    h += `<div class="card"><h2>功率和效率</h2><div class="kv">${hasP ? kv("NP", fx(s.np_w), "W") + kv("平均功率", fx(s.avg_power_w), "W") : ""}${kv("效率因子 EF", fx(s.efficiency_factor, 2))}${kv("有氧脱耦", isNum(s.decoupling_pct) ? fx(s.decoupling_pct, 1) : "–", isNum(s.decoupling_pct) ? "%" : "")}${isNum(s.tss) ? kv("IF", fx(s.intensity_factor, 2)) + kv("TSS", fx(s.tss)) : ""}</div>`;
    const durs = [["5", "5 秒"], ["60", "1 分"], ["300", "5 分"], ["1200", "20 分"]].filter(([k]) => isNum(mmp[k]));
    if (durs.length) { const mx = Math.max(...durs.map(([k]) => mmp[k])); h += `<div class="sec" style="margin:14px 0 4px">最佳功率</div>` + durs.map(([k, n]) => `<div style="display:grid;grid-template-columns:50px 1fr 60px;gap:8px;align-items:center;font-size:13px;margin:6px 0"><span class="sub">${n}</span><div class="bar" style="height:10px;background:transparent"><div style="width:${(mmp[k] / mx * 100).toFixed(1)}%;background:var(--load);border-radius:3px"></div></div><span class="num" style="text-align:right">${fx(mmp[k])} W</span></div>`).join(""); }
    h += `</div>`;
  }
  h += `<details class="more card"><summary>更多</summary><div class="kv" style="margin-top:8px">${kv("最大心率", fx(s.max_hr), "bpm")}${kv("Banister TRIMP", fx(s.trimp_banister))}${kv("Edwards TRIMP", fx(s.edwards_trimp))}</div>
    <div class="muted" style="margin-top:8px">${esc(s.activity_type || "")} · 数据流来自 ${esc(srcName(s.stream_source) || "–")}${!isNum(s.tss) && hasP ? " · 还没设 FTP，所以没有 IF 和 TSS" : ""}${(s.flags || []).length ? " · 标记：" + s.flags.map(esc).join("，") : ""}</div></details>`;
  return h;
}

/* Personal baseline band, same method as the hub (ln-median-mad-7v28-v1): for each day, the 28 days ending
   7 days earlier give median ± 0.5 x 1.4826 x MAD on ln values; the line is the 7-day mean. Display only. */
function baseBand(it) {
  const byDay = new Map(it.map(r => [r.date, Math.log(r.value)]));
  const lo = [], hi = [], avg7 = [];
  for (const r of it) {
    const win = [], rec = [];
    for (let k = 7; k < 35; k++) { const v = byDay.get(mdAgo(r.date, k)); if (isNum(v)) win.push(v); }
    for (let k = 0; k < 7; k++) { const v = byDay.get(mdAgo(r.date, k)); if (isNum(v)) rec.push(v); }
    const m = median(win), mad = win.length >= 14 ? median(win.map(v => Math.abs(v - m))) : null, b = isNum(mad) ? 0.5 * 1.4826 * mad : null;
    lo.push(isNum(b) ? Math.exp(m - b) : null); hi.push(isNum(b) ? Math.exp(m + b) : null);
    avg7.push(rec.length >= 4 ? Math.exp(rec.reduce((a, v) => a + v, 0) / rec.length) : null);
  }
  return {lo, hi, avg7};
}
/* One vertical bar per night from onset to wake; y = clock time (evening at the top). */
function sleepTiming(rows) {
  const W = CW(), H = 210, L = 40, R = 8, T = 8, B = 22, n = rows.length;
  const on = rows.map(r => r.sleep_onset_min), off = rows.map(r => r.sleep_offset_min);
  const all = on.concat(off).filter(isNum); if (!all.length) return `<div class="empty">没有数据</div>`;
  const lo = Math.floor((Math.min(...all) - 30) / 60) * 60, hi = Math.ceil((Math.max(...all) + 30) / 60) * 60;
  const Y = m => T + (m - lo) / (hi - lo) * (H - T - B), bw = (W - L - R) / n;
  let g = "";
  for (let m = lo; m <= hi; m += (hi - lo) > 720 ? 180 : 120) g += `<line x1="${L}" x2="${W - R}" y1="${Y(m).toFixed(1)}" y2="${Y(m).toFixed(1)}" stroke="var(--line)"/><text x="${L - 5}" y="${(Y(m) + 3).toFixed(1)}" text-anchor="end">${clockMin(m)}</text>`;
  const mo = median(on), mf = median(off);
  [mo, mf].forEach(m => { if (isNum(m)) g += `<line x1="${L}" x2="${W - R}" y1="${Y(m).toFixed(1)}" y2="${Y(m).toFixed(1)}" stroke="var(--sleep)" stroke-dasharray="4 3" opacity=".7"/>`; });
  rows.forEach((r, i) => { if (isNum(on[i]) && isNum(off[i]) && off[i] > on[i]) { const x = L + i * bw + bw * 0.2; g += `<rect x="${x.toFixed(1)}" y="${Y(on[i]).toFixed(1)}" width="${(bw * 0.6).toFixed(1)}" height="${(Y(off[i]) - Y(on[i])).toFixed(1)}" rx="${Math.min(3, bw * 0.3).toFixed(1)}" fill="var(--sleep)" opacity=".85"/>`; } });
  const step = Math.ceil(n / Math.max(3, Math.floor(W / 90)));
  rows.forEach((r, i) => { if (i % step === 0) g += `<text x="${(L + (i + 0.5) * bw).toFixed(1)}" y="${H - 6}" text-anchor="middle">${md2(r.date_local)}</text>`; });
  g += `<g class="xh"></g>`;
  const svg = `<svg class="chart" viewBox="0 0 ${W} ${H}" role="img" aria-label="入睡和醒来时间">${g}</svg>`;
  return wrapChart({kind: "bar", signed: true, W, H, L, R, T, B, n, labels: rows.map(r => mdCn(r.date_local)),
    series: [{name: "入睡", color: "var(--sleep)", vals: on, fmt: clockMin}, {name: "醒来", color: "var(--sleep-t)", vals: off, fmt: clockMin}]}, svg);
}
/* EF is deliberately display-only; sparse windows never imply a fitness trend. */
function efTrendCard(load) {
  const ef = load && load.ef_trend;
  if (!ef) return ""; // compatible with older backends which omit the optional key
  const statusText = {l2_unavailable: "暂无训练分析数据，暂时不能计算效率趋势。", hr_max_missing: "缺少最大心率数据，暂时不能计算效率趋势。"};
  const runNote = ef.run_skip_reason === "no_grade_adjustment" ? "跑步暂不计算：缺少坡度校正。" : "";
  if (ef.status !== "ok") return `<div class="ef-card"><div class="ct"><span>骑行效率趋势</span><span class="badge b-soft">自定义／未验证</span></div><div class="empty">${esc(statusText[ef.status] || "暂时没有效率趋势数据。")}</div><div class="muted">${runNote}</div></div>`;
  const groups = (ef.series || []).filter(s => s && s.sport === "ride").map(s => {
    const points = (s.points || []).slice().sort((a, b) => String(a.date).localeCompare(String(b.date)));
    const usable = points.filter(p => Number.isFinite(p.n) && p.n >= 3 && isNum(p.median_ef));
    const key = `${s.activity_type || ""}\u0000${s.stream_source || ""}\u0000${s.basis || ""}`;
    return {s, points, usable, key};
  }).filter(g => g.usable.length).sort((a, b) => b.usable.length - a.usable.length || a.key.localeCompare(b.key));
  if (!groups.length) return `<div class="ef-card"><div class="ct"><span>骑行效率趋势</span><span class="badge b-soft">自定义／未验证</span></div><div class="empty">没有达到 3 次合格骑行的同类 28 天窗口，暂不显示趋势。</div><div class="muted">${runNote}</div></div>`;
  const {s, points, usable} = groups[0];
  const vals = points.map(p => Number.isFinite(p.n) && p.n >= 3 && isNum(p.median_ef) ? p.median_ef : null);
  const name = `${SPORT[s.activity_type] || s.activity_type || "骑行"}${s.stream_source ? " · " + srcName(s.stream_source) : ""}`;
  const detail = points.map(p => `${esc(mdCn(p.date))}：${Number.isFinite(p.n) ? p.n : "–"}/${Number.isFinite(p.total) ? p.total : "–"}（${isNum(p.coverage) ? fx(p.coverage * 100, 0) + "%" : "–"}）`).join(" · ");
  return `<div class="ef-card"><div class="ct"><span>骑行效率趋势</span><span class="badge b-soft">自定义／未验证</span></div>
    <div class="sub">${esc(name)} · 28 天滑动中位数 · ${usable.length} 个可用日 · W/bpm</div>
    ${lineChart(points.map(p => md2(p.date)), [{vals, color: "var(--load)", dots: true, name: "效率", fmt: v => fx(v, 2)}], {h: 104, w: CWS(), label: "骑行效率趋势", unit: "W/bpm", tipLabels: points.map(p => mdCn(p.date))})}
    <details class="more"><summary>查看每个点的 n/总数与覆盖率</summary><div class="muted" style="margin-top:4px">${detail || "没有可用点"}</div></details>
    <div class="muted">按心率范围筛选，并非固定心率测试。${runNote}</div></div>`;
}
pages.trends = async () => {
  const TABS = [["load", "负荷"], ["recovery", "恢复"], ["glucose", "血糖"], ["power", "功率"], ["week", "周报"]];
  let tab = sessionStorage.getItem("phh.ttab") || "load"; if (!TABS.some(([k]) => k === tab)) tab = "load";
  const period = sessionStorage.getItem("phh.period") || "week";
  const lab = r => period === "week" ? md2(r.period_start) : `${+r.period_start.slice(5, 7)}月`;
  const periodChips = `<div class="chips"><button class="chip ${period === "week" ? "on" : ""}" data-act="period" data-v="week">按周</button><button class="chip ${period === "month" ? "on" : ""}" data-act="period" data-v="month">按月</button></div>`;
  let h = `<div class="top"><h1>趋势</h1></div><div class="seg" role="tablist">${TABS.map(([k, v]) => `<button role="tab" aria-selected="${k === tab}" class="${k === tab ? "on" : ""}" data-act="ttab" data-v="${k}">${v}</button>`).join("")}</div>`;
  const periods = () => api(`analytics/periods?period=${period}&limit=${period === "week" ? 16 : 12}`).then(P => (P.items || []).slice().sort((a, b) => a.period_start < b.period_start ? -1 : 1));

  if (tab === "load") {
    const [items, L] = await Promise.all([periods(), tryApi("analytics/training-load?days=180&include_ef_trend=true")]);
    const cur = items[items.length - 1] || {};
    const kv = (k, v, u = "") => `<div><div class="k">${k}</div><div class="v">${v}<span class="unit">${u}</span></div></div>`;
    h += `<div class="card"><div class="ct"><span>${period === "week" ? "本周" : "本月"} ${cur.period_start ? md2(cur.period_start) + "–" + md2(cur.period_end) : ""}${cur.complete === false ? " · 未结束" : ""}</span>${periodChips}</div>
      <div class="kv">${kv("次数", fx(cur.sessions))}${kv("时长", hm(cur.duration_s))}${kv("距离", isNum(cur.distance_m) ? fx(cur.distance_m / 1000) : "–", "km")}${kv("负荷 TRIMP", fx(cur.trimp))}</div></div>`;
    const sports = ["ride", "run", "swim", "walk", "strength", "other"], sc = {ride: "var(--load)", run: "var(--ctl)", swim: "var(--rec)", walk: "var(--z1)", strength: "var(--sleep)", other: "var(--z0)"};
    const used = sports.filter(sp => items.some(r => r.by_sport && r.by_sport[sp]));
    h += `<div class="card"><div class="ct"><span>每${period === "week" ? "周" : "月"}训练时长（小时）</span></div>
      ${barChart(items.map(lab), used.map(sp => ({color: sc[sp], name: SPORT[sp], vals: items.map(r => r.by_sport && r.by_sport[sp] ? r.by_sport[sp].duration_s / 3600 : 0)})), {fmt: v => v.toFixed(0), tipFmt: v => hm(v * 3600), label: "训练时长", tipLabels: items.map(r => (period === "week" ? mdCn(r.period_start) + " 这周" : r.period_start.slice(0, 7))), total: i => `${fx(items[i].sessions)} 次 · 负荷 ${fx(items[i].trimp)}`})}
      <div class="legend">${used.map(sp => `<span><i style="background:${sc[sp]}"></i>${SPORT[sp]}</span>`).join("")}</div></div>`;
    const LI = (L.items || []).slice().sort((a, b) => a.date < b.date ? -1 : 1), last = LI[LI.length - 1] || {};
    h += `<div class="card"><div class="ct"><span>体能和疲劳 · 180 天</span></div>
      <div class="kv" style="grid-template-columns:repeat(3,1fr)">${kv(`<span style="color:var(--ctl-t)">体能 CTL</span>`, fx(last.ctl))}${kv(`<span style="color:var(--atl)">疲劳 ATL</span>`, fx(last.atl))}${kv(`<span style="color:var(--load-t)">状态 TSB</span>`, fx(last.tsb))}</div>
      ${L.__error ? errBox(L.__error) : lineChart(LI.map(r => md2(r.date)), [{vals: LI.map(r => r.ctl), color: "var(--ctl)", name: "体能"}, {vals: LI.map(r => r.atl), color: "var(--atl)", width: 1.3, name: "疲劳"}], {h: 200, group: "pmc", tipLabels: LI.map(r => mdCn(r.date)), label: "180 天体能和疲劳"})}
      ${efTrendCard(L)}
      <div class="lbl-s" style="margin-top:14px">状态 TSB <span class="muted">· 体能减疲劳，看现在处在哪个区间</span></div>
      ${L.__error ? "" : lineChart(LI.map(r => md2(r.date)), [{vals: LI.map(r => r.tsb), color: "var(--tx)", width: 1.6, name: "状态"}], {h: 150, group: "pmc", zero: true, min: -40, max: 30, tipLabels: LI.map(r => mdCn(r.date)), label: "TSB 区间",
        bands: [{from: 5, to: 999, color: "var(--ctl)", op: 0.12}, {from: -10, to: 5, color: "var(--z1)", op: 0.12}, {from: -30, to: -10, color: "var(--good)", op: 0.15}, {from: -999, to: -30, color: "var(--poor)", op: 0.13}]})}
      <div class="legend"><span><i style="background:var(--ctl);opacity:.5;height:8px"></i>新鲜 &gt;5</span><span><i style="background:var(--z1);opacity:.5;height:8px"></i>过渡 −10–5</span><span><i style="background:var(--good);opacity:.5;height:8px"></i>有效训练 −30–−10</span><span><i style="background:var(--poor);opacity:.5;height:8px"></i>过度 &lt;−30</span></div>
      <details class="more"><summary>这几个数是什么意思</summary><div class="sub" style="margin-top:6px">体能（CTL）是 42 天的平均负荷，疲劳（ATL）是 7 天的平均负荷，状态（TSB）是今天开始时的体能减疲劳。TSB 低于 −10 说明正在积累疲劳，高于 5 说明恢复得比较充分。负荷用心率算（Banister TRIMP），和 intervals.icu 的数值不能直接比。</div></details></div>`;
  }

  if (tab === "recovery") {
    const [hrv, rhr, items, D60] = await Promise.all([tryApi("analytics/baselines?metric=hrvSDNN&days=90"), tryApi("analytics/baselines?metric=restingHR&days=90"), periods(), tryApi("analytics/daily?days=60")]);
    const base = (B, title, color, unit) => {
      const lt = B.latest || {}, it = (B.items || []).filter(r => !lt.source_system || r.source_system === lt.source_system).sort((a, b) => a.date < b.date ? -1 : 1);
      const sc2 = {within: color, above: "var(--load)", below: "var(--ctl)", insufficient_data: "var(--line2)"};
      return `<div class="card"><div class="ct"><span style="color:${color}">${title} · 90 天</span><span>${esc(srcName(lt.source_system))}</span></div>
        <div><span class="big">${fx(lt.value)}</span><span class="unit">${unit}</span> <span class="sub">${({within: "7 天平均在你的基线范围内", above: "7 天平均高于基线", below: "7 天平均低于基线", insufficient_data: "基线数据还不够"})[lt.state] || ""}</span></div>
        ${B.__error ? errBox(B.__error) : it.length ? (() => { const bb = baseBand(it); return lineChart(it.map(r => md2(r.date)), [{area: [bb.lo, bb.hi], color: "var(--good)", op: 0.16, name: "平时范围"}, {vals: it.map(r => r.value), color: "var(--z0)", width: 1, dots: true, dotColor: i => sc2[it[i].state] || color, name: "当天"}, {vals: bb.avg7, color, width: 2.4, name: "7 天平均"}], {h: 170, w: CWS(), label: title, unit, tipLabels: it.map(r => mdCn(r.date))}); })() : `<div class="empty">没有数据</div>`}
        ${!B.__error && it.length ? `<div class="legend"><span><i style="background:var(--good);opacity:.4;height:8px"></i>平时范围</span><span><i style="background:${color}"></i>7 天平均</span><span><i style="background:var(--z0)"></i>当天</span></div>` : ""}</div>`;
    };
    h += `<div class="grid">${base(hrv, "HRV", "var(--rec)", "ms")}${base(rhr, "静息心率", "var(--rec-t)", "bpm")}</div>`;
    h += `<div class="muted" style="margin:6px 2px 0">绿色带是你的平时范围（前 28 天），粗线是 7 天平均，线落在带外说明和平时不一样。点是当天的值：橙色偏高，蓝色偏低。</div>`;
    h += `<div data-hrv-beats><div class="card"><div class="ct"><span>夜间 HRV（逐拍心跳）</span></div><div class="muted">正在读取逐拍数据……</div></div></div>`;
    const sl = items.filter(r => isNum(r.sleep_s_mean));
    if (sl.length) h += `<div class="card" style="margin-top:12px"><div class="ct"><span style="color:var(--sleep-t)">平均睡眠（小时）</span>${periodChips}</div>${barChart(sl.map(lab), [{color: "var(--sleep)", name: "平均睡眠", vals: sl.map(r => r.sleep_s_mean / 3600)}], {h: 140, fmt: v => v.toFixed(0), tipFmt: v => hm(v * 3600), label: "平均睡眠", tipLabels: sl.map(r => period === "week" ? mdCn(r.period_start) + " 这周" : r.period_start.slice(0, 7))})}</div>`;
    const DR = (D60.items || []).slice().sort((x, y) => x.date_local < y.date_local ? -1 : 1).slice(-42);
    if (D60.__error) h += errBox(D60.__error);
    else if (DR.some(r => isNum(r.sleep_onset_min))) {
      const on = DR.map(r => r.sleep_onset_min), off = DR.map(r => r.sleep_offset_min), lastS = latestWith(DR, "sleep_sri");
      h += `<div class="card" style="margin-top:12px"><div class="ct"><span style="color:var(--sleep-t)">几点睡、几点醒 · 42 晚</span><span>${isNum(median(on)) ? "平时 " + clockMin(median(on)) + "–" + clockMin(median(off)) : ""}</span></div>
        ${sleepTiming(DR)}
        <div class="muted">每根竖条是一晚，从入睡到醒来；虚线是 42 晚的中位数。越整齐说明作息越规律。</div></div>`;
      const sri = DR.map(r => r.sleep_sri);
      h += `<div class="card" style="margin-top:12px"><div class="ct"><span style="color:var(--sleep-t)">睡眠规律指数（SRI）</span><span>${lastS ? "最近 " + fx(lastS.sleep_sri) : ""}</span></div>
        ${sri.some(isNum) ? lineChart(DR.map(r => md2(r.date_local)), [{vals: sri, color: "var(--sleep)", name: "规律指数", width: 2, bridge: 2}], {h: 150, min: 60, max: 100, tipLabels: DR.map(r => mdCn(r.date_local)), label: "睡眠规律指数", fmt: v => fx(v)}) : `<div class="empty">要连续 7 晚都有记录才算得出来。</div>`}
        <div class="muted">0–100，比较相邻两天同一时刻是睡是醒，越高越规律（Phillips 等 2017）。要 7 晚都有记录才有值。</div></div>`;
      const shr = DR.map(r => r.sleeping_hr), shm = DR.map(r => r.sleeping_hr_min);
      if (shr.some(isNum)) h += `<div class="card" style="margin-top:12px"><div class="ct"><span style="color:var(--rec-t)">睡眠心率 · 42 晚</span><span>${(() => { const r = latestWith(DR, "sleeping_hr"); return r ? "最近 " + fx(r.sleeping_hr) + " / 最低 " + fx(r.sleeping_hr_min) + " bpm" : ""; })()}</span></div>
        ${lineChart(DR.map(r => md2(r.date_local)), [{vals: shr, color: "var(--rec)", name: "均值", width: 2}, {vals: shm, color: "var(--rec-t)", name: "最低", width: 1.2, dash: true}], {h: 150, unit: "bpm", tipLabels: DR.map(r => mdCn(r.date_local)), label: "睡眠心率"})}
        <div class="legend"><span><i style="background:var(--rec)"></i>睡眠期间平均</span><span><i style="background:var(--rec-t)"></i>睡眠期间最低</span></div></div>`;
    }
  }

  if (tab === "glucose") {
    const [agp, agp15, items] = await Promise.all([tryApi("analytics/glucose?days=14"), tryApi("analytics/glucose/agp?days=14"), periods()]);
    h += `<div class="card"><div class="ct"><span style="color:var(--glu-t)">一天里的血糖 · 最近 14 天</span><span>${agp && agp.readings ? agp.readings.toLocaleString() + " 个读数" : ""}</span></div>`;
    const fine = agp15 && !agp15.__error && (agp15.items || []).some(r => isNum(r.p50));
    if (fine || (agp && !agp.__error && (agp.agp || []).length)) {
      const a = fine ? agp15.items.slice().sort((x, y) => x.bin - y.bin) : agp.agp.slice().sort((x, y) => x.hour - y.hour);
      const lb = fine ? a.map(r => `${r.bin / 4}时`) : a.map(r => `${r.hour}时`);
      h += lineChart(lb, [{area: [gArr(a.map(r => r.p5)), gArr(a.map(r => r.p95))], color: "var(--glu)", op: 0.1, name: "90% 的日子", fmt: G1}, {area: [gArr(a.map(r => r.p25)), gArr(a.map(r => r.p75))], color: "var(--glu)", op: 0.22, name: "一半的日子", fmt: G1}, {vals: gArr(a.map(r => r.p50)), color: "var(--glu)", name: "中位数", fmt: G1}],
        {h: 200, unit: "mmol/L", xEvery: fine ? 24 : 6, tipLabels: fine ? a.map(r => `${pad(Math.floor(r.bin / 4))}:${pad(r.bin % 4 * 15)}`) : a.map(r => `${pad(r.hour)}:00`), min: 3.3, max: 11.1, bands: [{from: 3.9, to: 10, color: "var(--inr)", op: 0.07}], label: "血糖 AGP"}) + `<div class="legend"><span><i style="background:var(--glu)"></i>中位数</span><span>深色带是一半日子落在的范围，浅色带是 90% 的日子</span></div>`;
    } else h += agp && agp.__error ? errBox(agp.__error) : `<div class="empty">最近 14 天没有血糖读数。</div>`;
    h += `</div>`;
    const gi = items.filter(r => isNum(r.tir_70_180));
    if (gi.length) h += `<div class="card"><div class="ct"><span>3.9–10.0 范围内的时间</span>${periodChips}</div>${barChart(gi.map(lab), [{color: "var(--low)", name: "低于 3.9", vals: gi.map(r => r.tbr_70 || 0)}, {color: "var(--inr)", name: "3.9–10.0", vals: gi.map(r => r.tir_70_180)}, {color: "var(--high)", name: "高于 10.0", vals: gi.map(r => r.tar_180 || 0)}], {max: 100, h: 140, fmt: v => v.toFixed(0) + "%", tipFmt: v => fx(v, 1) + "%", label: "血糖时间占比", tipLabels: gi.map(r => period === "week" ? mdCn(r.period_start) + " 这周" : r.period_start.slice(0, 7))})}${tirBar(gi[gi.length - 1])}</div>`;
    const ex = (agp && agp.exercise || []).slice().sort((x, y) => x.date < y.date ? 1 : -1).slice(0, 8);
    if (ex.length) h += `<div class="card"><div class="ct"><span>运动前后</span></div>` + ex.map(r => `<div class="row"><div class="l"><div class="t1">${mdCn(r.date)} · ${SPORT[r.sport] || esc(r.sport)} ${fx(r.minutes)} 分</div><div class="t2">运动前 ${gfx(r.pre_30min_mean)} → 最低 ${gfx(r.during_min)} → 结束 ${gfx(r.end_value)}，之后 2 小时最低 ${gfx(r.post_2h_min)}（mmol/L）</div></div></div>`).join("") + `</div>`;
    const nights = (agp && agp.nights || []).slice().sort((x, y) => x.date < y.date ? -1 : 1);
    if (nights.length) h += `<div class="card"><div class="ct"><span>夜里 0–6 点</span></div>` + lineChart(nights.map(r => md2(r.date)), [{name: "平均", vals: gArr(nights.map(r => r.mean)), fmt: G1, color: "var(--glu)", dots: true, dotColor: i => nights[i].sensor_start ? "var(--tx3)" : (nights[i].pct_below_70 > 0 ? "var(--low)" : "var(--glu)")}, {name: "最低", vals: gArr(nights.map(r => r.min)), fmt: G1, color: "var(--low)", dash: true, width: 1.2}], {h: 140, min: 3.3, unit: "mmol/L", label: "夜间血糖", tipLabels: nights.map(r => mdCn(r.date) + " 夜里")}) + `<div class="legend"><span><i style="background:var(--glu)"></i>平均</span><span><i style="background:var(--low)"></i>最低</span></div></div>`;
    h += extras().fuelingCard(await tryApi("analytics/fueling?days=180"));
    h += `<div class="muted" style="margin:6px 2px">只描述分布，不做诊断。</div>`;
  }

  if (tab === "week") h += extras().weeklyCard(await tryApi("reviews/weekly?limit=12"));
  if (tab === "load") {
    const [steady, sports] = await Promise.all([tryApi("analytics/consistency"), tryApi("analytics/multisport?weeks=12")]);
    h += algo().consistencyCard(steady) + algo().multisportCard(sports);
  }

  if (tab === "power") {
    const [ftp, curve] = await Promise.all([tryApi("analytics/ftp-estimate"), tryApi("analytics/power-curve?days=90&compare=last_year")]);
    const [status, zone, confirmed, tired, mass, model] = await Promise.all([tryApi("analytics/load-status"), tryApi("analytics/heart-zones/candidate?sport=cycling"),
      tryApi("analytics/heart-zones/confirmed"), tryApi("analytics/durability?days=90"), tryApi("analytics/body-mass?days=90"), tryApi("analytics/banister")]);
    h += algo().ftpCard(status) + extras().powerCard(curve) + algo().zonesCard(zone, confirmed) + algo().durabilityCard(tired) + algo().massCard(mass) + algo().banisterCard(model);
    if (ftp && !ftp.__error && ftp.windows) {
      const w = ftp.windows, rf = ftp.reference || {};
      const best = w.last_42_days || w.last_90_days;
      h += `<div class="card"><div class="ct"><span style="color:var(--load-t)">FTP 估算</span><span>截至 ${mdCn(ftp.as_of)}</span></div>
        <div><span class="big">${best ? fx(best.ftp_20min_95_w) : "–"}</span><span class="unit">W</span> <span class="sub">${w.last_42_days ? "近 42 天" : "近 90 天"}最佳 20 分钟 × 95%</span></div>
        <div class="kv" style="margin-top:10px">${w.last_90_days ? `<div><div class="k">近 90 天</div><div class="v">${fx(w.last_90_days.ftp_20min_95_w)}<span class="unit">W</span></div></div>` : ""}
          <div><div class="k">intervals.icu eFTP</div><div class="v">${fx(rf.intervals_eftp_latest_w && rf.intervals_eftp_latest_w.watts)}<span class="unit">W</span></div></div>
          <div><div class="k">intervals.icu 设定</div><div class="v">${fx(rf.intervals_ftp_setting_w && rf.intervals_ftp_setting_w.watts)}<span class="unit">W</span></div></div></div>
        <div class="muted" style="margin-top:8px">只是估算：最近没全力骑过的话会偏低。中枢算 IF 和 TSS 要用你自己确认的 FTP，${rf.hub_ftp_setting_w ? `现在是 ${fx(rf.hub_ftp_setting_w.watts)} W` : "现在还没设"}。</div></div>`;
    } else h += ftp && ftp.__error ? errBox(ftp.__error) : `<div class="card"><div class="empty">没有功率数据。</div></div>`;
  }
  return h;
};

const TOOLCN = {get_overview: "概览", get_daily_health: "每日健康", get_sessions: "训练记录", get_periods: "周月汇总", get_baseline: "基线",
  get_power_records: "功率记录", get_annotations: "标注", get_profile: "档案", get_insights: "规律",
  add_annotation: "记了标注", set_profile: "更新了档案", add_insight: "记了规律"};
const QUICK = ["今天适合练什么？", "这周负荷是不是太大了？", "最近恢复怎么样？", "帮我排一下未来 3 天", "运动前后血糖有什么规律？"];
function answerHtml(text, meta, tools) {
  const used = [...new Set((tools || []).map(t => TOOLCN[t] || t))];
  return `<div class="md">${md(text)}</div><div class="muted amet">${meta}${used.length ? ` · 查了：${used.map(esc).join("、")}` : ""}</div>`;
}
/* Conversations (multi-turn, streamed). #/ask = new chat, #/ask/<thread id>, #/ask/legacy = old single Q&A. */
let CHAT = {busy: false, ctl: null, thread: null};
const chatErr = e => e === "aborted" ? "已停止。" : e === 401 || e === "unauthorized" || e === "access_jwt_expired" ? "登录已过期，刷新页面重新登录。"
  : /^access_/.test(String(e)) ? "这个账号没有权限。" : e === "coach_not_configured" ? "中枢的 AI 还没配置，暂时不能提问。"
  : /^provider_/.test(String(e)) ? "模型服务商出错了，可以稍后再问一次。" : e === 0 || e === "network" ? "连不上中枢，检查网络后再试。" : "出错了（" + esc(e) + "）。";
function threadList(items, cur) {
  return `<div class="thl-h"><span>对话</span><a class="btn primary sm" href="#/ask">新对话</a></div>` +
    (items.length ? items.map(t => `<a class="thl-i${String(t.id) === String(cur) ? " on" : ""}" href="#/ask/${encodeURIComponent(t.id)}"><div class="t1">${esc(t.title || "未命名对话")}</div><div class="t2">${esc((t.last_preview || "").slice(0, 60))}</div></a>`).join("") : `<div class="empty" style="padding:8px 12px">还没有对话。</div>`) +
    `<a class="thl-i${cur === "legacy" ? " on" : ""}" href="#/ask/legacy"><div class="t1">以前的单次问答</div><div class="t2">改版前的提问记录</div></a>`;
}
pages.ask = async (arg) => {
  const tid = arg ? decodeURIComponent(arg) : null;
  const [T, cur] = await Promise.all([tryApi("coach/threads?limit=30"), tid === "legacy" ? tryApi("coach/reports?type=coach_answer&limit=30") : tid ? tryApi(`coach/threads/${encodeURIComponent(tid)}`) : Promise.resolve(null)]);
  CHAT.thread = tid && tid !== "legacy" ? tid : null;
  const items = T.items || [];
  let msgs = "";
  if (cur && cur.__error) msgs = errBox(cur.__error);
  else if (tid === "legacy") msgs = (cur.items || []).slice().reverse().map(r => `${r.question ? `<div class="q">${esc(r.question)}</div>` : ""}<div class="a">${answerHtml(r.content, localTime(r.created_at), r.tools)}</div>`).join("") || `<div class="empty">没有以前的问答。</div>`;
  else if (cur) msgs = (cur.messages || []).map(m => m.role === "user" ? `<div class="q">${esc(m.content)}</div>` : `<div class="a">${answerHtml(m.content, localTime(m.created_at), m.tools)}</div>`).join("");
  const title = tid === "legacy" ? "以前的单次问答" : cur && !cur.__error ? cur.title || "对话" : "新对话";
  const welcome = !tid ? `<div class="welcome"><div class="wt">想了解什么？</div><div class="sub">AI 会先查你的训练、恢复、睡眠和血糖数据再回答，可以接着追问。</div>
    <div class="sugg">${QUICK.map(q => `<button type="button" class="chip" data-act="quick" data-q="${esc(q)}">${esc(q)}</button>`).join("")}</div></div>` : "";
  return `<div class="chatwrap"><aside class="thl" id="thl">${T.__error ? errBox(T.__error) : threadList(items, tid)}</aside><div class="scrim" data-act="drawer"></div>
    <section class="chatmain"><div class="chatbar"><button class="iconbtn" data-act="drawer" aria-label="对话列表"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"><path d="M4 7h16M4 12h16M4 17h10"/></svg></button>
      <div class="ctitle" id="ctitle">${esc(title)}</div><a class="iconbtn" href="#/ask" aria-label="新对话"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M12 20h9"/><path d="M16.5 3.5a2.1 2.1 0 0 1 3 3L7 19l-4 1 1-4z"/></svg></a></div>
    <div class="chat" id="chat">${welcome}${msgs}</div>
    ${tid === "legacy" ? "" : `<form class="composer" id="askf"><div class="askrow"><textarea id="askq" maxlength="1000" rows="1" placeholder="${tid ? "继续追问…" : "问点什么…"}" aria-label="消息"></textarea>
      <button class="sendbtn" type="submit" id="asks" aria-label="发送"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 19V5M5 12l7-7 7 7"/></svg></button></div>
      <div class="muted hint">Enter 发送，Shift+Enter 换行。回答前通常要先查 10–30 秒数据。</div></form>`}</section></div>`;
};
function wireAsk() {
  const q = document.getElementById("askq"), c = document.getElementById("chat");
  if (c.lastElementChild && !c.querySelector(".welcome")) c.lastElementChild.scrollIntoView({block: "end"});
  if (!q) return;
  const grow = () => { q.style.height = ""; q.style.height = Math.min(q.scrollHeight, 180) + "px"; };
  q.addEventListener("input", grow);
  q.addEventListener("keydown", e => { if (e.key === "Enter" && !e.shiftKey && !e.isComposing && e.keyCode !== 229) { e.preventDefault(); submitAsk(); } });
  document.getElementById("askf").addEventListener("submit", e => { e.preventDefault(); if (CHAT.busy) { CHAT.ctl && CHAT.ctl.abort(); } else submitAsk(); });
}
function setBusy(on) {
  CHAT.busy = on;
  const b = document.getElementById("asks"); if (!b) return;
  b.classList.toggle("stop", on); b.setAttribute("aria-label", on ? "停止" : "发送");
  b.innerHTML = on ? `<svg viewBox="0 0 24 24"><rect x="7" y="7" width="10" height="10" rx="2" fill="currentColor"/></svg>` : `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 19V5M5 12l7-7 7 7"/></svg>`;
}
async function submitAsk() {
  const q = document.getElementById("askq"), chat = document.getElementById("chat");
  const text = q.value.trim();
  if (!text || CHAT.busy) { q.focus(); return; }
  const w = chat.querySelector(".welcome"); if (w) w.remove();
  chat.insertAdjacentHTML("beforeend", `<div class="q">${esc(text)}</div><div class="a live"><div class="status"><span class="spin"></span><span class="stx">思考中…</span></div><div class="md"></div></div>`);
  const box = chat.lastElementChild, out = box.querySelector(".md"), stx = box.querySelector(".stx"), stl = box.querySelector(".status");
  q.value = ""; q.style.height = ""; setBusy(true);
  box.scrollIntoView({block: "end", behavior: "smooth"});
  const ctl = new AbortController(); CHAT.ctl = ctl;
  let buf = "", raf = 0, err = null, done = null, tools = [];
  const paint = () => { raf = 0; out.innerHTML = md(buf); const nearEnd = window.innerHeight + window.scrollY > document.body.scrollHeight - 220; if (nearEnd) box.scrollIntoView({block: "end"}); };
  const handle = (ev, d) => {
    if (ev === "thread" && d.thread_id != null) { const was = CHAT.thread; CHAT.thread = String(d.thread_id); if (!was) { history.replaceState(null, "", "#/ask/" + encodeURIComponent(d.thread_id)); const t = document.getElementById("ctitle"); if (t) t.textContent = d.title || "对话"; } }
    else if (ev === "tool") { if (d.status === "start") { stl.hidden = false; stx.textContent = "正在查看：" + (d.label || TOOLCN[d.name] || d.name); } else tools.push(d.name); }
    else if (ev === "delta") { stl.hidden = true; buf += d.text || ""; if (!raf) raf = requestAnimationFrame(paint); }
    else if (ev === "reset") { buf = ""; out.innerHTML = ""; stl.hidden = false; stx.textContent = "思考中…"; }
    else if (ev === "done") done = d;
    else if (ev === "error") err = d.code || "error";
  };
  try {
    const res = await fetch(API + "coach/chat", {method: "POST", credentials: "same-origin", redirect: "manual", signal: ctl.signal,
      headers: {"Content-Type": "application/json", "Accept": "text/event-stream"}, body: JSON.stringify(CHAT.thread ? {message: text, thread_id: CHAT.thread} : {message: text})});
    if (res.type === "opaqueredirect" || res.status === 403) throw {code: "unauthorized"};
    if (!res.ok || !res.body) { let det = res.status; try { const j = await res.json(); if (typeof j.detail === "string") det = j.detail; } catch (e) {} throw {code: det}; }
    const rd = res.body.getReader(), dec = new TextDecoder(); let pend = "";
    for (;;) {
      const {value, done: end} = await rd.read(); if (end) break;
      pend += dec.decode(value, {stream: true}).replace(/\r\n/g, "\n");
      let k;
      while ((k = pend.indexOf("\n\n")) >= 0) {
        const block = pend.slice(0, k); pend = pend.slice(k + 2);
        let ev = "message", data = "";
        for (const line of block.split("\n")) { if (line.startsWith(":")) continue; if (line.startsWith("event:")) ev = line.slice(6).trim(); else if (line.startsWith("data:")) data += line.slice(5).trim(); }
        if (data) { try { handle(ev, JSON.parse(data)); } catch (e) {} }
      }
    }
    if (!done && !err) err = "network";
  } catch (e) { err = e && e.name === "AbortError" ? "aborted" : e && e.code != null ? e.code : "network"; }
  if (raf) { cancelAnimationFrame(raf); paint(); }
  stl.hidden = true; box.classList.remove("live");
  const used = [...new Set(((done && done.tools) || tools).map(t => TOOLCN[t] || t))];
  box.insertAdjacentHTML("beforeend", `<div class="muted amet">${err ? `<span style="color:var(--bad)">${chatErr(err)}</span>` : "刚刚"}${used.length ? ` · 查了：${used.map(esc).join("、")}` : ""}</div>`);
  if (err && !buf) out.remove();
  if (err && err !== "aborted" && !buf) { q.value = text; }
  setBusy(false); CHAT.ctl = null; clearCache();
  const T = await tryApi("coach/threads?limit=30"); const l = document.getElementById("thl"); if (l && !T.__error) l.innerHTML = threadList(T.items || [], CHAT.thread);
}

pages.more = async () => `<div class="top"><h1>更多</h1></div><div class="card">
  <a class="row" href="#/notes"><div class="l"><div class="t1">标注和档案</div><div class="t2">生病、出差等事件，目标和长期档案</div></div><span class="muted">›</span></a>
  <a class="row" href="#/status"><div class="l"><div class="t1">数据状态</div><div class="t2">导入、备份和各数据源的更新时间</div></div><span class="muted">›</span></a></div>
  <p class="muted" style="margin-top:16px">在 Safari 里点“分享 → 添加到主屏幕”，就能像 App 一样全屏打开。</p>`;

/* quick "记一笔" (dated events) shared by the today and notes pages */
const QUICKK = [["illness", "生病"], ["injury", "受伤"], ["sleep_disruption", "没睡好"], ["life_stress", "压力大"], ["travel", "出差"], ["race", "比赛"], ["rest", "休息"], ["note", "其他"]];
const annPh = {illness: "比如：感冒，低烧", injury: "比如：左膝疼", sleep_disruption: "比如：凌晨 3 点醒了", life_stress: "比如：赶论文", travel: "比如：去北京开会", race: "比赛名称或距离", rest: "可以不填", note: "想记下的事"};
function quickAnnCard(title) {
  return `<div class="card" id="qann"><div class="ct"><span>${title}</span><span class="muted">AI 分析时会考虑进去</span></div>
    <div class="chips">${QUICKK.map(([k, v]) => `<button type="button" class="chip" data-act="annkind" data-k="${k}">${v}</button>`).join("")}</div>
    <form id="qannf" hidden style="margin-top:10px"><input type="hidden" id="qk">
      <input type="text" id="qt" maxlength="300" placeholder="说明（可不填）">
      <div class="grid2" style="margin-top:8px"><div><label class="f" for="qd1">从</label><input type="date" id="qd1" value="${todayStr()}" required></div><div><label class="f" for="qd2">到（可不填）</label><input type="date" id="qd2"></div></div>
      <div style="margin-top:10px;display:flex;gap:8px;align-items:center"><button class="btn primary" type="submit">保存</button><button class="btn" type="button" data-act="anncancel">取消</button><span id="qerr" class="sub"></span></div></form></div>`;
}
function annRow(a, today) {
  const ongoing = a.date_start <= today && (a.date_end || a.date_start) >= today;
  return `<div class="row"><div class="l"><div class="t1">${KIND[a.kind] || esc(a.kind)}${a.text && a.text !== (KIND[a.kind] || "") ? " · " + esc(a.text) : ""}</div>
    <div class="t2">${mdCn(a.date_start)}${a.date_end && a.date_end !== a.date_start ? " 至 " + mdCn(a.date_end) : ""}${ongoing ? " · 进行中" : ""} · ${a.author === "ai" ? "AI 按你的话记录" : "你记录"}</div></div>
    <button class="linkbtn" data-act="retract" data-id="${a.id}">撤销</button></div>`;
}
async function submitQuickAnn(ev) {
  ev.preventDefault();
  const k = document.getElementById("qk").value, e = document.getElementById("qerr");
  const body = {kind: k, date_start: document.getElementById("qd1").value, text: document.getElementById("qt").value.trim() || KIND[k] || k};
  const d2 = document.getElementById("qd2").value; if (d2) body.date_end = d2;
  if (!body.date_start) { e.textContent = "选一个开始日期。"; return; }
  if (d2 && d2 < body.date_start) { e.textContent = "结束日期不能早于开始日期。"; return; }
  try { await api("knowledge/annotations", {method: "POST", body}); clearCache(); render(); }
  catch (x) { e.innerHTML = `<span style="color:var(--bad)">保存失败（${esc(x.detail || x.status)}）</span>`; }
}

const PPH = {goal: "比如：明年 5 月前 FTP 提到 280 W", target_event: "比如：2027 年 4 月 100 km 骑行赛", availability: "比如：工作日每天 1 小时，周末一次 3 小时",
  constraints: "比如：左膝不适，避免长时间爬坡", preferences: "比如：喜欢户外，不喜欢骑行台", training_background: "比如：骑车 5 年，以前跑过马拉松",
  health_context_user_stated: "你愿意告诉 AI 的健康情况", notes: "其他想让 AI 知道的"};
pages.notes = async () => {
  const today = todayStr();
  const [A, P, I] = await Promise.all([tryApi("knowledge/annotations?days=730"), tryApi("knowledge/profile"), tryApi("knowledge/insights")]);
  const ann = (A.items || []).slice().sort((a, b) => a.date_start < b.date_start ? 1 : -1);
  const prof = P.profile || {};
  let h = `<div class="top"><h1>标注和档案</h1></div>`;
  h += quickAnnCard("记一笔");
  h += `<div class="sec">事件</div><div class="card">${A.__error ? errBox(A.__error) : ann.length ? ann.map(a => annRow(a, today)).join("") : `<div class="empty">还没有事件。生病、出差、比赛这些会影响数据，记下来 AI 分析时会考虑。</div>`}</div>`;
  h += `<div class="sec">长期档案</div><form class="card" id="proff">${P.__error ? errBox(P.__error) : Object.entries(PKEY).map(([k, v]) => {
      const e = prof[k], val = e && typeof e === "object" ? e.value : e;
      return `<label class="f" for="p_${k}">${v}${e && e.author === "ai" ? ` <span class="badge b-soft">AI 记录</span>` : ""}</label><textarea id="p_${k}" data-k="${k}" data-orig="${esc(val || "")}" maxlength="400" rows="2" placeholder="${esc(PPH[k] || "未填写")}">${esc(val || "")}</textarea>`; }).join("")}
    <div style="margin-top:12px;display:flex;gap:8px;align-items:center"><button class="btn primary" type="submit">保存档案</button><span id="perr" class="sub"></span></div>
    <div class="muted" style="margin-top:6px">只保存改动过的项；旧内容会保留在历史里。清空一项不会删除它。</div></form>`;
  const ins = I.items || [];
  h += `<div class="sec">AI 发现的规律</div><div class="card">${I.__error ? errBox(I.__error) : ins.length ? ins.map(x => `<div class="row"><div class="l"><div class="t1">${esc(x.topic)}：${esc(x.text)}</div><div class="t2">证据：${esc(x.evidence)}</div></div></div>`).join("") : `<div class="empty">还没有。AI 只记录至少 4 周数据支持的规律。</div>`}</div>`;
  return h;
};
async function submitProfile(ev) {
  ev.preventDefault();
  const e = document.getElementById("perr"), changed = [...document.querySelectorAll("#proff textarea")].filter(t => t.value.trim() && t.value.trim() !== t.dataset.orig.trim());
  if (!changed.length) { e.textContent = "没有改动。"; return; }
  e.textContent = "保存中…";
  try { for (const t of changed) await api("knowledge/profile", {method: "POST", body: {key: t.dataset.k, value: t.value.trim()}}); clearCache(); render(); }
  catch (x) { e.innerHTML = `<span style="color:var(--bad)">保存失败（${esc(x.detail || x.status)}）</span>`; }
}

const STN = {ok: "正常", not_configured: "未配置", stale: "过期", failing: "失败", missing: "缺失", warning: "注意"};
const stClass = st => st === "ok" ? "b-ok" : st === "not_configured" ? "b-soft" : st === "stale" || st === "warning" ? "b-warn" : "b-bad";
const stRank = st => ({failing: 0, missing: 0, stale: 1, warning: 1, not_configured: 3, ok: 2})[st] ?? 1;
const worst = (...xs) => xs.filter(Boolean).sort((a, b) => stRank(a) - stRank(b))[0] || "missing";
pages.status = async () => {
  const s = await api("hub/status");
  const C = {...(s.checks || {}), ...(s.optional_checks || {})}, d = s.data || {}, now = Date.now();
  const ago2 = c => c && c.last_run_at ? ago(c.age_minutes) : "从未运行";
  const act = d.activities_by_source || {}, hk = d.healthkit_raw || {};
  const lastAct = k => act[k] && act[k].latest_start_utc && Date.parse(act[k].latest_start_utc) <= now + 86400000 ? "最近一次运动 " + localTime(act[k].latest_start_utc) : "";
  const rows = [
    {name: "iPhone 健康数据", c: C.healthkit_upload, detail: [hk.samples ? hk.samples.toLocaleString() + " 条" : "", "睡眠、HRV、静息心率、步数"].filter(Boolean).join(" · "), hint: "手机解锁并打开 HealthKit Bridge 时上传"},
    {name: "血糖（Ottai CGM）", c: C.nightscout_sync, detail: "每 5 分钟从 Nightscout 取一次"},
    {name: "Garmin 运动", c: {...(C.garmin_sync || {}), state: worst(C.garmin_sync && C.garmin_sync.state, C.garmin_ingest && C.garmin_ingest.state), reason: (C.garmin_ingest && C.garmin_ingest.reason) || (C.garmin_sync && C.garmin_sync.reason)}, detail: lastAct("garmin_fit")},
    {name: "intervals.icu", c: C.intervals_sync, detail: [lastAct("intervals_icu"), d.wellness_latest_date ? "健康数据到 " + mdCn(d.wellness_latest_date) : ""].filter(Boolean).join(" · ")},
    {name: "晨间建议", c: C.coach_daily, detail: "每天 06:30 生成，06:40 推送到 Telegram"},
    {name: "数据库备份", c: C.backup, detail: "每天一次"},
    {name: "Dropbox 归档", c: C.archive, detail: "加密后存到 Dropbox"},
  ].map(r => ({...r, st: (r.c && r.c.state) || "missing"}));
  const bad = rows.filter(r => r.st !== "ok" && r.st !== "not_configured");
  rows.sort((a, b) => stRank(a.st) - stRank(b.st));
  let h = `<div class="top"><h1>数据状态</h1><span class="muted">${localTime(s.generated_at)} · <button class="linkbtn" data-act="refresh">刷新</button></span></div>`;
  h += `<div class="card statushero ${bad.length ? "warn" : ""}"><div class="big">${bad.length ? `${bad.length} 项需要注意` : "一切正常"}</div><div class="sub">${bad.length ? bad.map(r => r.name).join("、") : "数据都在按时更新。"}</div></div>`;
  h += `<div class="card">` + rows.map(r => `<div class="row"><div class="l"><div class="t1">${r.name}</div>
      <div class="t2">${r.c && r.c.last_run_at ? "更新于 " + ago2(r.c) : "从未运行"}${r.detail ? " · " + esc(r.detail) : ""}</div>
      ${r.c && r.c.reason ? `<div class="t2" style="color:var(--bad)">${esc(r.c.reason)}</div>` : ""}${r.st !== "ok" && r.hint ? `<div class="t2">${esc(r.hint)}</div>` : ""}</div>
      <span class="badge ${stClass(r.st)}">${esc(STN[r.st] || r.st)}</span></div>`).join("") + `</div>`;
  const srcLabel = {garmin_fit: "Garmin FIT 文件", intervals_icu: "intervals.icu", strava_export: "Strava 导出"};
  h += `<details class="more card"><summary>技术详情</summary>
    <div class="sec" style="margin:10px 0 4px">运动记录来源</div>${Object.entries(act).map(([k, v]) => { const fut = Date.parse(v.latest_start_utc) > now + 86400000;
      return `<div class="row"><div class="l"><div class="t1">${srcLabel[k] || esc(k)}</div><div class="t2">${v.activities} 次 · 最近 ${localTime(v.latest_start_utc)}</div></div>${fut ? `<span class="badge b-warn">有时间在未来的记录</span>` : ""}</div>`; }).join("")}
    <div class="sec" style="margin:10px 0 4px">后台任务</div>${Object.entries(C).map(([k, c]) => `<div class="row"><div class="l"><div class="t1 num" style="font-size:13px">${esc(k)}</div><div class="t2">${c.last_run_at ? localTime(c.last_run_at) : "从未运行"}${c.reason ? " · " + esc(c.reason) : ""}</div></div><span class="badge ${stClass(c.state)}">${esc(STN[c.state] || c.state)}</span></div>`).join("")}
    <p class="muted" style="margin-top:8px">${esc(s.status_version || "")} · 这里只显示状态，不显示健康数值。</p></details>`;
  return h;
};
/* red dot on the nav when the hub reports a problem (status is cached 60 s by api()) */
async function updateAlertDot() {
  const s = await tryApi("hub/status");
  const on = !!(s && !s.__error && s.environment !== "staging" && s.overall && s.overall !== "ok");
  document.querySelectorAll('[data-nav="more"],[data-nav="status"]').forEach(a => a.classList.toggle("alert", on));
}

function algo() {
  return globalThis.PHHAlgo.make({api, esc, fx, isNum, lineChart, barChart, errBox, md2,
    refresh: () => { clearCache(); render(); }});
}
function extras() {
  return globalThis.PHHExtras.make({api, gapNote, esc, fx, isNum, lineChart, errBox, mdCn, gfx, gArr, G1,
    refresh: () => { clearCache(); render(); }});
}

/* ---------- router ---------- */
let seq = 0;
let activeRideMap = null;
let energyWatch = {token: 0, poll: null, clock: null, focus: null};
function stopEnergyWatch() {
  energyWatch.token++;
  if (energyWatch.poll) clearInterval(energyWatch.poll);
  if (energyWatch.clock) clearInterval(energyWatch.clock);
  if (energyWatch.focus) window.removeEventListener("focus", energyWatch.focus);
  energyWatch.poll = energyWatch.clock = energyWatch.focus = null;
}
function startEnergyWatch(renderToken) {
  stopEnergyWatch();
  const token = energyWatch.token, date = todayStr();
  let inFlight = false;
  const poll = async () => {
    const active = () => token === energyWatch.token && seq === renderToken && date === todayStr();
    if (inFlight || !active() || document.visibilityState !== "visible") return;
    const card = document.querySelector(".energy-card"); if (card?.dataset.energyDate !== date) return;
    inFlight = true;
    try {
      const sync = await tryApi(`analytics/energy/sync?date=${date}`, {noCache: true});
      if (!active() || sync.__error || typeof sync.revision !== "string" || sync.revision === card.dataset.energyRevision) return;
      const payload = await tryApi(`analytics/energy?date=${date}&revision=${encodeURIComponent(sync.revision)}`, {noCache: true});
      if (!active() || payload.__error || payload.date_local !== date || !payload.revision || !card.isConnected) return;
      card.outerHTML = energyCard(payload, date);
      wireCharts(document.querySelector(".energy-card"));
      const tension = await tryApi(`analytics/tension?date=${date}`, {noCache: true});
      const shown = document.querySelector(".x-tension");
      if (active() && shown && !tension.__error) shown.outerHTML = extras().tensionCard(tension);
    } finally { inFlight = false; }
  };
  const updateClock = () => {
    const card = document.querySelector(".energy-card");
    if (!card) return;
    const reading = card.querySelector("[data-energy-reading]");
    if (reading) { const raw = card.dataset.energyValue; reading.innerHTML = energyReading({as_of: card.dataset.energyAsOf, current_value: raw === "" ? null : Number(raw), date_local: date}, date); }
  };
  // Keep the live age independent from the refresh poll; the boundary at 3 h must update.
  const initial = document.querySelector(".energy-card");
  if (initial) {
    updateClock();
  }
  energyWatch.poll = setInterval(poll, 30000);
  energyWatch.clock = setInterval(updateClock, 30000);
  energyWatch.focus = poll;
  window.addEventListener("focus", poll);
  if (initial) void poll();
}
async function loadRecoveryBeats(host, generation, hash) {
  // Trends tabs share a hash; a later render can even be on Recovery again.
  const isCurrent = () => generation === seq && location.hash === hash && sessionStorage.getItem("phh.ttab") === "recovery" && host.isConnected;
  // A stale response must neither replace the visible card nor poison the next visit's cache.
  // This optional card has its own error state, even if its request loses authorization.
  const beats = await api("analytics/hrv-beats?days=30", {shouldCache: isCurrent}).catch(error => ({__error: error}));
  if (!isCurrent()) return;
  host.innerHTML = extras().beatsCard(beats);
  wireCharts(host);
}
async function render() {
  const hash = location.hash;
  const [, name = "today", arg] = (hash || "#/today").split("/");
  const page = pages[name] ? name : "today";
  stopEnergyWatch();
  document.querySelectorAll("[data-nav]").forEach(a => a.classList.toggle("on", a.dataset.nav === page || (page === "notes" || page === "status") && a.dataset.nav === "more" && a.closest(".tabs")));
  const my = ++seq;
  activeRideMap?.dispose(); activeRideMap = null;
  $view.innerHTML = skel();
  CH = [];
  let html;
  try { html = await pages[page](arg); }
  catch (e) { html = e.status === 401 ? loginView(e) : errBox(e); }
  if (my !== seq) return;
  $view.innerHTML = html;
  wireCharts($view);
  const beatsHost = page === "trends" && $view.querySelector("[data-hrv-beats]");
  if (beatsHost) void loadRecoveryBeats(beatsHost, my, hash);
  const mapHost = $view.querySelector("[data-ride-map]");
  if (mapHost && globalThis.PHHRideMap) activeRideMap = globalThis.PHHRideMap.mount(mapHost, mapHost.dataset.activityId, {preview: mapHost.dataset.rideMap === "preview"});
  updateAlertDot().catch(() => {});
  document.title = ({today: "今天", training: "训练", trends: "趋势", ask: "问 AI", notes: "标注和档案", status: "数据状态", more: "更多"}[page] || "") + " · 健康中枢";
  if (page === "ask") wireAsk();
  if (page === "today") {
    startEnergyWatch(my);
  }
  const qf = document.getElementById("qannf"); if (qf) qf.addEventListener("submit", submitQuickAnn);
  const pf = document.getElementById("proff"); if (pf) pf.addEventListener("submit", submitProfile);
}
$view.addEventListener("click", async ev => {
  const t = ev.target.closest("[data-act]"); if (!t) return;
  const act = t.dataset.act;
  if (act.startsWith("x-")) return extras().handle(t);
  if (act.startsWith("a-")) return algo().handle(t);
  if (act === "refresh") { clearCache(); render(); }
  else if (act === "feel") {
    const buttons = t.closest(".feel-buttons").querySelectorAll("button");
    const error = t.closest(".checkin-card").querySelector("[data-checkin-error]");
    if (t.disabled) return;
    error.textContent = "";
    buttons.forEach(b => b.disabled = true);
    try { await api(`checkin/${t.dataset.date}`, {method:"PUT", body:{feel:Number(t.dataset.v)}}); clearCache(); render(); }
    catch (e) {
      buttons.forEach(b => b.disabled = false);
      error.textContent = e.status === 401 ? "保存失败：请刷新登录后重试。" : "保存失败，请重试。";
    }
  }
  else if (act === "expand") { const el = document.getElementById(t.dataset.target); const open = el.classList.toggle("clamp"); t.textContent = open ? "展开全文" : "收起"; }
  else if (act === "sport") { sessionStorage.setItem("phh.sport", t.dataset.v); render(); }
  else if (act === "ttab") { sessionStorage.setItem("phh.ttab", t.dataset.v); render(); }
  else if (act === "annkind") { const f = document.getElementById("qannf"); document.querySelectorAll("[data-act=annkind]").forEach(x => x.classList.toggle("on", x === t)); document.getElementById("qk").value = t.dataset.k; const q = document.getElementById("qt"); q.placeholder = annPh[t.dataset.k] || "说明（可不填）"; f.hidden = false; q.focus(); }
  else if (act === "anncancel") { document.getElementById("qannf").hidden = true; document.querySelectorAll("[data-act=annkind]").forEach(x => x.classList.remove("on")); }
  else if (act === "drawer") { const w = document.querySelector(".chatwrap"); if (w) w.classList.toggle("open"); }
  else if (act === "quick") { const q = document.getElementById("askq"); q.value = t.dataset.q; submitAsk(); }
  else if (act === "period") { sessionStorage.setItem("phh.period", t.dataset.v); render(); }
  else if (act === "retract") { if (!confirm("撤销这条标注？记录会保留，但不再参与分析。")) return; try { await api(`knowledge/annotations/${t.dataset.id}/retract`, {method: "POST"}); clearCache(); render(); } catch (e) { alert("撤销失败：" + (e.detail || e.status)); } }
  else if (act === "cancel") render();
});
$view.addEventListener("change", async ev => {
  const t = ev.target.closest("[data-act=training-setting]"); if (!t) return;
  if (t.disabled || !Object.hasOwn(trainingModes, t.value)) return;
  const error = t.closest(".training-advice").querySelector("[data-training-setting-error]");
  error.textContent = "";
  t.disabled = true;
  try { await api("coach/training-settings", {method:"PUT", body:{training_aggressiveness:t.value}}); clearCache(); if (t.isConnected) render(); }
  catch (e) { t.value = t.dataset.saved; t.disabled = false; error.textContent = "训练积极度保存失败，请重试。"; }
});
let rz, lastW = $view.clientWidth; window.addEventListener("resize", () => { clearTimeout(rz); rz = setTimeout(() => { if (Math.abs($view.clientWidth - lastW) > 40 && !document.querySelector("textarea:focus,input:focus")) { lastW = $view.clientWidth; render(); } }, 300); });
window.addEventListener("hashchange", () => { if (CHAT.ctl) CHAT.ctl.abort(); render(); window.scrollTo(0, 0); });
render();
if ("serviceWorker" in navigator) navigator.serviceWorker.register("sw.js").catch(() => {});
})();
