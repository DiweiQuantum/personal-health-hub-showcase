"use strict";
/* Cards for the algorithm candidates: load status and FTP confirmation, heart zones, durability, body mass,
   Banister, consistency and multisport load. A disabled candidate route (404) simply hides its card. */
(function (global) {
const SPORT = {ride: "骑行", run: "跑步", swim: "游泳", walk: "步行", hike: "徒步", strength: "力量", row: "划船", other: "其他"};
const COLOR = {ride: "var(--load)", run: "var(--ctl)", swim: "var(--rec)", walk: "var(--z1)", hike: "var(--z3)", strength: "var(--sleep)", row: "var(--atl)", other: "var(--z0)"};
const badge = `<span class="badge b-soft">候选 · 未验证</span>`;

function make(c) {
  const {esc, fx, isNum} = c;
  const card = (cls, title, body) => `<section class="card x-algo ${cls}"><div class="ct"><h2>${title}</h2>${badge}</div>${body}</section>`;
  const failed = (d, cls, title) => !d || d.__error?.status === 404 ? "" : d.__error ? card(cls, title,
    d.__error.status === 503 ? `<p class="empty">尚未计算。</p>` : c.errBox(d.__error)) : null;
  const guard = (d, cls, title, body) => { const f = failed(d, cls, title); return f !== null ? f : card(cls, title, body()); };
  const metrics = items => `<dl class="home-metrics">${items.map(([k, v]) => `<div><dt>${k}</dt><dd>${v}</dd></div>`).join("")}</dl>`;
  const num = (v, unit = "", digits = 0) => isNum(v) ? fx(v, digits) + unit : "–";

  const ftpCard = d => guard(d, "x-ftp", "FTP 和功率负荷", () => `<p class="x-notice">${esc(d.text)}</p>` +
    metrics([["当前 FTP", num(d.ftp?.watts, " W")], ["状态", d.ftp_confirmed ? "已确认" : d.ftp ? "来自 intervals，未确认" : "没有"]]) +
    `<div class="x-form"><label>FTP（W） <input type="number" inputmode="numeric" min="50" max="600" data-ftp-watts value="${isNum(d.ftp?.watts) ? fx(d.ftp.watts) : ""}"></label>
      <label>从哪天起 <input type="date" data-ftp-date></label><button type="button" class="btn" data-act="a-ftp-set">确认 FTP</button></div>
    <p class="muted">日期留空表示今天。只有你确认后才写入；下次分析后生效。</p><p class="muted" role="alert" data-x-error></p>`);

  function zonesCard(d, confirmed) {
    return guard(d, "x-zones", "骑行心率区间（待确认）", () => {
      const now = confirmed?.cycling || {}, same = isNum(d.lthr) && now.lthr === d.lthr && now.hr_max === d.hr_max;
      if (d.status !== "candidate") return `<p class="empty">心率记录不够，暂时给不出候选区间。</p>`;
      const rows = (d.zones || []).map(z => `<div class="muted">Z${fx(z.zone)}：${isNum(z.min_bpm) ? fx(z.min_bpm) : "0"}${isNum(z.max_bpm_exclusive) ? "–" + fx(z.max_bpm_exclusive - 1) : " 以上"} bpm</div>`).join("");
      return metrics([["最大心率", num(d.hr_max, " bpm")], ["阈值心率", num(d.lthr, " bpm")], ["静息", num(d.hr_rest, " bpm")]]) + rows +
        (same ? `<p class="muted">这组区间已经确认。</p>` : `<button type="button" class="btn primary" data-act="a-zones-confirm" data-candidate="${esc(JSON.stringify(d))}">确认使用这组区间</button>`) +
        `<p class="muted">从你的运动记录估算，不是实验室测试。</p><p class="muted" role="alert" data-x-error></p>`;
    });
  }

  const durabilityCard = d => guard(d, "x-durability", "抗疲劳", () => {
    const r = d.retained_power || {};
    return `<p class="muted">最近 ${fx(d.window_days)} 天 ${fx((d.items || []).length)} 次有功率的骑行：消耗 2000 kJ 之后还能保持多少功率。</p>` +
      (r.series || []).map(s => `<div class="row"><div class="l"><div class="t1">${({best_5min: "5 分钟功率", best_20min: "20 分钟功率"})[s.window] || esc(String(s.window))}</div><div class="t2">${isNum(s.ratio) ? `保留 ${fx(s.ratio * 100)}%` : "样本不足，暂不给比例"}（${fx(s.sample_n)} 次）</div></div></div>`).join("");
  });

  const massCard = d => guard(d, "x-mass", "体重和功率体重比", () => {
    if (!(d.mass || []).length) return `<p class="empty">暂无体重数据，可用体重秤同步到 Apple 健康。</p>`;
    const m = d.mass, last = m[m.length - 1], p = (d.power_to_mass || []).filter(x => isNum(x.ftp_w_per_kg)).pop();
    return metrics([["体重趋势", num(last.ewma_kg, " kg", 1)], ["FTP/体重", p ? num(p.ftp_w_per_kg, " W/kg", 2) : "确认 FTP 后显示"]]) +
      c.lineChart(m.map(x => c.md2(x.date)), [{vals: m.map(x => x.ewma_kg), color: "var(--ctl)", name: "趋势", fmt: v => v.toFixed(1)}], {h: 130, unit: "kg", label: "体重趋势"});
  });

  const banisterCard = d => guard(d, "x-banister", "个人训练响应模型", () => d.status !== "ok" ? `<p class="empty">${esc(d.reason_text || "数据不足。")}</p>` :
    Object.entries(d.fits || {}).map(([k, f]) => `<p>${k === "300" ? "5 分钟" : "20 分钟"}功率：${f.accepted ? `采用个人参数（${num(f.parameters?.tau1_days)} / ${num(f.parameters?.tau2_days)} 天）` : "沿用 42/7 天"}，样本 ${num(f.n)}</p>`).join(""));

  const consistencyCard = d => guard(d, "x-consistency", "训练规律性", () => {
    const w = d.weeks || [];
    return metrics([["连续达标", `${fx(d.streak)} 周`], ["达标率", isNum(d.met_rate) ? fx(d.met_rate * 100) + "%" : "数据不足"], ["断档", `${fx(d.gap_weeks)} 周`]]) +
      `<div class="x-weeks">${w.map(x => `<span class="x-week ${x.met === true ? "met" : x.met === false ? "miss" : ""}" title="${esc(x.week)}">${x.met === true ? "✓" : x.met === false ? "✗" : "·"}</span>`).join("")}</div>
      <p class="muted">达标＝实际负荷达到当周目标的 80%（可评估 ${fx(d.assessed_weeks)} 周）。</p>`;
  });

  const multisportCard = d => guard(d, "x-multisport", "各项运动负荷", () => {
    const w = d.weeks || [], sports = [...new Set(w.flatMap(x => Object.keys(x.sports || {})))];
    const unscored = w.reduce((n, x) => n + Object.values(x.sports || {}).reduce((a, s) => a + (s.unscored_sessions || 0), 0), 0);
    const scored = w.some(x => Object.values(x.sports || {}).some(s => isNum(s.tss_points)));
    return (scored ? c.barChart(w.map(x => c.md2(x.week)), sports.map(s => ({name: SPORT[s] || esc(s), color: COLOR[s] || "var(--z0)", vals: w.map(x => x.sports?.[s]?.tss_points || 0)})), {h: 140, label: "各项运动每周功率负荷"})
      : `<p class="empty">还没有可评分的功率负荷。</p>`) +
      sports.map(s => `<div class="muted">${SPORT[s] || esc(s)}：${fx(w.reduce((a, x) => a + (x.sports?.[s]?.sessions || 0), 0))} 次</div>`).join("") +
      (unscored ? `<p class="muted">${fx(unscored)} 次没有功率负荷评分，不画进柱子。</p>` : "") +
      (d.running_threshold?.threshold_pace_s_per_km ? `<p class="muted">跑步阈值配速候选 ${Math.floor(d.running_threshold.threshold_pace_s_per_km / 60)}:${String(Math.round(d.running_threshold.threshold_pace_s_per_km % 60)).padStart(2, "0")} /km</p>` : "");
  });

  async function handle(t) {
    const act = t.dataset.act, host = t.closest(".card"), error = host?.querySelector("[data-x-error]");
    let request;
    if (act === "a-ftp-set") {
      const watts = Number(host.querySelector("[data-ftp-watts]").value), day = host.querySelector("[data-ftp-date]").value;
      if (!Number.isInteger(watts) || watts < 50 || watts > 600) { error.textContent = "请输入 50–600 的整数。"; return; }
      if (!confirm(`确认 FTP 为 ${watts} W${day ? `（从 ${day} 起）` : ""}？`)) return;
      request = ["power/ftp-set", {method: "POST", body: day ? {watts, effective_from: day} : {watts}}];
    } else if (act === "a-zones-confirm") {
      const candidate = JSON.parse(t.dataset.candidate);
      if (!confirm(`确认最大心率 ${candidate.hr_max}、阈值 ${candidate.lthr} bpm？`)) return;
      request = ["analytics/heart-zones/confirm", {method: "POST", body: {candidate, candidate_token: candidate.candidate_token}}];
    } else return;
    t.disabled = true; error.textContent = "";
    try { await c.api(...request); c.refresh(); }
    catch (e) {
      t.disabled = false;
      error.textContent = e.detail === "confirmation_requires_signed_in_user" ? "需要用邮箱登录后才能确认，请刷新页面重新登录。" : e.detail === "stale_candidate_token" ? "候选值已变化，请刷新后再确认。" : "保存失败，请重试。";
    }
  }
  return {ftpCard, zonesCard, durabilityCard, massCard, banisterCard, consistencyCard, multisportCard, handle};
}
global.PHHAlgo = {make};
})(globalThis);
