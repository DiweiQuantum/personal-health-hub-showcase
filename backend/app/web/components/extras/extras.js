"use strict";
/* Cards for alerts, bedtime, training drafts, ride fueling, power curve, weekly review and route temperature.
   Renders HTML strings with the helpers app.js passes in; every server string is escaped. */
(function (global) {
const NOT_YET = "尚未计算。";
const LEVEL = {attention: "注意", warning: "警示"};
const KIND = {hard: "强度", endurance: "耐力", recovery: "恢复"};
const STATUS = {draft: "草稿", pushed: "已推送", withdrawn: "已撤回"};
const DURATION = {under_60: "60 分钟以内", "60_90": "60–90 分钟", over_90: "90 分钟以上"};
const INTENSITY = {easy: "低强度", moderate: "中强度", hard: "高强度", unknown: "强度未知"};
const WINDOW = {5: "5秒", 60: "1分", 300: "5分", 480: "8分", 720: "12分", 1200: "20分", 3600: "60分"};
const badge = `<span class="badge b-soft">候选 · 未验证</span>`;

function make(c) {
  const {esc, fx, isNum} = c;
  const card = (cls, title, body, mark = badge) =>
    `<section class="card ${cls}"><div class="ct"><h2>${title}</h2>${mark}</div>${body}</section>`;
  const failed = (d, cls, title) => !d?.__error ? "" :
    card(cls, title, d.__error.status === 503 ? `<p class="empty">${NOT_YET}</p>` : c.errBox(d.__error), "");
  const show = (v, unit = "", digits = 0) => isNum(v) ? fx(v, digits) + unit : "–";
  const mmol = v => isNum(v) ? c.gfx(v) : "–";
  const metric = (k, v) => `<div><dt>${k}</dt><dd>${v}</dd></div>`;
  const metrics = items => `<dl class="home-metrics">${items.map(([k, v]) => metric(k, v)).join("")}</dl>`;

  function alertBanner(d) {
    const a = d?.active;
    if (!a) return "";
    return `<div class="banner ${a.level === "warning" ? "bad" : "warn"} x-alert" role="status"><strong>身体指标提醒（${LEVEL[a.level] || ""}，${esc(a.date)}）</strong>
      <ul>${(a.reasons || []).map(r => `<li>${esc(r)}</li>`).join("")}</ul>建议降低训练强度，注意休息。这是和你自己平时的对比，不是诊断。</div>`;
  }

  function bedtimeCard(d) {
    if (!d || d.__error) return failed(d, "x-bedtime", "今晚几点睡");
    const s = d.settings || {enabled: true, time: "21:00"};
    const body = (d.bedtime ? `<p class="advice-summary">建议 ${esc(d.bedtime)} 前上床</p><p>${esc(d.why || "")}</p>${d.tip ? `<p class="x-notice">${esc(d.tip)}</p>` : ""}` + metrics([
      ["目标睡眠", show(d.target_sleep_h, " 小时", 1)], ["近 7 晚欠账", isNum(d.debt_min) ? fx(d.debt_min / 60, 1) + " 小时" : "数据不足"],
      ["常见起床", esc(d.usual_wake || "–")]]) : `<p class="empty">睡眠记录不够，暂时给不出建议。</p>`) +
      `<div class="x-form"><label><input type="checkbox" data-bed-enabled ${s.enabled ? "checked" : ""}> 晚间提醒</label>
        <label>时间 <input type="time" data-bed-time value="${esc(s.time)}"></label>
        <button type="button" class="btn" data-act="x-bed-save">保存</button></div>
      <p class="muted">欠账超过 30 分钟或明天有强度课时才提醒，每周最多 3 次；只是今天训练量大或压力偏高时，建议只在这里调整。</p><p class="muted" role="alert" data-x-error></p>`;
    return card("x-bedtime", "今晚几点睡", body);
  }

  function weekLine(w) {
    const parts = [`目标 ${show(w.target_trimp)}${w.deload ? "（减量周）" : ""}`, `已完成 ${show(w.done_trimp)}`, `计划 ${show(w.planned_trimp)}`];
    if (w.capped) parts.push(`原目标 ${show(w.formula_trimp)}，按近 4 周均值 ×${fx(w.cap_factor, 2)} 封顶`);
    if (w.shortfall_trimp > 0.5) parts.push(`排不下 ${show(w.shortfall_trimp)}`);
    return `<p class="muted">周起 ${esc(w.week_start)}：${parts.join(" · ")}（TRIMP）</p>`;
  }

  function planCard(d) {
    if (!d || d.__error) return failed(d, "x-plan", "课表草稿");
    const s = d.summary || {}, drafts = d.drafts || [];
    const rows = drafts.map(w => `<div class="x-draft"><div><div class="t1">${c.mdCn(w.date)} · ${esc(w.name)} ${fx(w.minutes)} 分钟 <span class="badge b-soft">${KIND[w.kind] || ""}</span></div>
      <div class="muted">${(w.steps || []).map(x => `${esc(x.name)} ${fx(x.minutes)}′ ${isNum(x.low_w) ? `${fx(x.low_w)}–${fx(x.high_w)} W` : `${fx(x.low_pct)}–${fx(x.high_pct)}%`}`).join(" · ")}</div></div>
      <div class="x-actions"><span class="muted">${STATUS[w.status] || ""}</span>${w.status === "pushed"
        ? `<button type="button" class="btn" data-act="x-plan-withdraw" data-date="${esc(w.date)}">撤回</button>`
        : `<button type="button" class="btn" data-act="x-plan-push" data-date="${esc(w.date)}" data-hash="${esc(w.content_hash)}">推送</button>`}</div></div>`).join("");
    const body = (s.pushed_conflict ? `<div class="banner bad">今天触发了刹车，但强度课已经推送到日历，请撤回。</div>` : "") +
      (s.weeks || []).map(weekLine).join("") + (rows || `<p class="empty">${esc(s.reason_text || "还没有草稿。")}</p>`) +
      `<button type="button" class="btn primary" data-act="x-plan-generate">按今天的状态重新生成</button>
       <p class="muted">只有点“推送”并确认后才会写入 intervals.icu 日历。</p><p class="muted" role="alert" data-x-error></p>`;
    return card("x-plan", "课表草稿", body);
  }

  function ridePanel(d) {
    if (!d) return "";
    if (d.__error) return d.__error.status === 404 ? "" : failed(d, "x-ride", "血糖与补给");
    const r = d.ride, g = r.carb_guidance || {}, intake = r.intake || {};
    const end = r.minutes + 120, labels = [];
    for (let m = -60; m <= end; m += 5) labels.push(m);
    const bin = (items, key) => labels.map(m => { const v = items.filter(p => p.minute >= m - 2.5 && p.minute < m + 2.5).map(p => p[key]); return v.length ? v.reduce((a, b) => a + b, 0) / v.length : null; });
    const x = labels.map(m => String(m)), tips = labels.map(m => `第 ${m} 分钟`), glucose = bin(d.glucose || [], "mg_dl"), power = bin(d.power || [], "watts");
    let charts = glucose.some(isNum) ? `<div class="lbl-s">血糖 mmol/L</div>` + c.lineChart(x, [{vals: c.gArr(glucose), color: "var(--glu)", name: "血糖", fmt: c.G1, bridge: 0, interp: 3}], {h: 120, min: 3.3, max: 10, unit: "mmol/L", group: "xr", tipLabels: tips, bands: [{from: 3.9, to: 10, color: "var(--inr)", op: 0.08}], label: "骑行血糖"}) : `<p class="empty">这次骑行没有血糖读数。</p>`;
    charts += c.gapNote(d.gaps, g => `第 ${g.from_minute}–${g.to_minute} 分钟`);
    if (power.some(isNum)) charts += `<div class="lbl-s">功率 W</div>` + c.lineChart(x, [{vals: power, color: "var(--load)", name: "功率"}], {h: 110, min: 0, unit: "W", group: "xr", tipLabels: tips, label: "骑行功率"});
    const carbs = g.g_per_hour && g.g_per_hour[1] ? `每小时 ${g.g_per_hour[0]}–${g.g_per_hour[1]} g${g.lean ? "（偏上半段）" : ""}${g.glucose_plus_fructose ? "，葡萄糖+果糖" : ""}` : "这个时长不必在骑行中补给";
    const flags = [r.sensor_start ? "传感器启动 24 小时内，读数可能偏差" : "", r.faded_with_normal_glucose ? "后半程功率下降，但血糖一直正常" : "", !r.covered ? "血糖读数覆盖不足" : ""].filter(Boolean);
    const body = `<p class="x-notice"><strong>${esc(d.notice)}</strong></p><p>建议补给：${carbs}</p>
      <p class="muted">${intake.recorded ? `记录的补给：每小时 ${fx(intake.g_per_hour)} g` : esc(intake.prompt || "暂无补给记录")}</p>${charts}` +
      metrics([["骑前", mmol(r.pre_value)], ["骑中最低", mmol(r.during_min)], ["低于 3.9", show(r.low_minutes, " 分钟")], ["骑后峰值", mmol(r.rebound_peak)]]) +
      `${flags.map(f => `<p class="muted">${f}</p>`).join("")}<p class="muted">横轴是从开始算起的分钟；一般运动营养指南，不是个人处方，不做诊断。</p>`;
    return card("x-ride", "血糖与补给", body);
  }

  function fuelingCard(d) {
    if (!d || d.__error) return failed(d, "x-fueling", "骑行补给");
    const groups = (d.groups || []).map(g => `<div class="row"><div class="l"><div class="t1">${DURATION[g.duration_group] || ""} · ${INTENSITY[g.intensity_group] || ""} · ${g.n} 次</div><div class="t2">${g.assessed
      ? `骑中最低中位 ${mmol(g.median_during_min)}，出现低血糖 ${g.rides_with_low} 次${isNum(g.median_onset_minute) ? `，约第 ${fx(g.median_onset_minute)} 分钟开始下降` : ""}`
      : "样本少于 5 次，只列不评"}</div></div></div>`).join("");
    return card("x-fueling", "骑行补给", `<p class="x-notice"><strong>${esc(d.notice)}</strong></p>
      <p class="muted">最近 ${d.days} 天 ${d.rides_total} 次骑行，${d.rides_covered} 次有足够的血糖数据。</p>${groups || `<p class="empty">还没有可分组的骑行。</p>`}`);
  }

  function powerCard(d) {
    if (!d || d.__error) return failed(d, "x-power", "功率曲线");
    const keys = (d.windows_s || []).filter(w => d.curve?.[w] || d.compare?.curve?.[w]);
    const series = [{vals: keys.map(w => d.curve?.[w]?.watts ?? null), color: "var(--load)", name: `近 ${d.days} 天`, dots: true}];
    if (d.compare) series.push({vals: keys.map(w => d.compare.curve?.[w]?.watts ?? null), color: "var(--z1)", name: "去年同期", dash: true, dots: true});
    const e = d.eftp || {}, s = d.suggestion, low = d.low_estimate;
    const body = (keys.length ? c.lineChart(keys.map(w => WINDOW[w] || w), series, {h: 180, unit: "W", xEvery: 1, label: "功率曲线"}) +
      `<div class="legend"><span><i style="background:var(--load)"></i>近 ${d.days} 天</span><span><i style="background:var(--z1)"></i>去年同期</span></div>` : `<p class="empty">这段时间没有功率数据。</p>`) +
      metrics([["估算 eFTP", show(e.watts, " W")], ["当前 FTP", show(d.ftp?.watts, " W")], ["来源", !e.methods?.length ? "–" : e.single_source ? "单一方法" : "两种方法"]]) +
      (low ? `<div class="banner warn">${esc(low.text)}</div>` : "") +
      (s ? `<div class="banner warn">连续 ${s.held_days} 天估算为 ${fx(s.watts)} W（当前 ${fx(s.current_w)} W）。<button type="button" class="btn primary" data-act="x-ftp-confirm" data-watts="${fx(s.watts)}">确认改为 ${fx(s.watts)} W</button></div>` : "") +
      (d.zones ? `<details class="more"><summary>训练区间</summary>${d.zones.map(z => `<div class="muted">${esc(z.name)}：${fx(z.min_w)}${isNum(z.max_w) ? "–" + fx(z.max_w) : " 以上"} W</div>`).join("")}</details>` : "") +
      `<p class="muted" role="alert" data-x-error></p>`;
    return card("x-power", "功率曲线", body);
  }

  function weeklyCard(d) {
    if (!d || d.__error) return failed(d, "x-weekly", "每周回顾");
    const items = d.items || [];
    return card("x-weekly", "每周回顾", items.map((w, i) => `<details class="more"${i ? "" : " open"}><summary>${esc(w.week_start)} ～ ${esc(w.week_end)}</summary>
      ${String(w.text || "").split("\n").slice(1).map(line => `<p>${esc(line)}</p>`).join("")}</details>`).join("") || `<p class="empty">还没有周报。</p>`);
  }

  function temperatureCard(d) {
    if (!d || d.__error) return "";
    const co = d.coefficients || {}, rows = (d.items || []).filter(r => isNum(r.temperature_c)).slice(0, 8);
    if (!rows.length) return "";
    return card("x-temp", "同路线温度修正", `<p class="muted">高于 ${fx(co.reference_c)} ℃ 每升 1 ℃ 心率减 ${fx(co.bpm_per_deg, 1)} 次。系数是<strong>${esc(co.label)}</strong>。</p>` +
      rows.map(r => `<div class="row"><div class="l"><div class="t1">${c.mdCn(r.date)} · ${fx(r.temperature_c, 1)} ℃</div><div class="t2">心率 ${show(r.avg_hr_bpm)} → 修正后 ${show(r.avg_hr_adjusted_bpm)}</div></div></div>`).join("") +
      `<p class="muted">风速查询未开启（需要把大致位置发给天气服务，等你批准）。</p>`);
  }

  function beatsCard(d) {
    if (!d || d.__error) return failed(d, "x-beats", "夜间 HRV（逐拍心跳）");
    const nights = (d.items || []).filter(r => isNum(r.night_ln_rmssd)), a = d.agreement || {}, last = nights[nights.length - 1];
    if (!(d.items || []).length) return card("x-beats", "夜间 HRV（逐拍心跳）", `<p class="empty">还没有逐拍心跳数据。</p><p class="muted">在手机 App 的“设置 → 高级 → 同步 → 数据类型目录”里打开“心搏序列”，授权后同步。现在的分数仍用 Apple 的 HRV（SDNN）。</p>`);
    const body = (last ? `<p class="advice-summary">${fx(last.night_rmssd)} ms</p><p class="muted">${c.mdCn(last.date_local)}夜间 RMSSD 中位数，${last.night_series} 段心跳；ln RMSSD ${fx(last.night_ln_rmssd, 2)}</p>` : `<p class="empty">有心跳数据，但还没有哪一夜够 ${d.min_night_series} 段有效记录。</p>`) +
      (nights.length > 1 ? c.lineChart(nights.map(r => r.date_local.slice(5)), [{vals: nights.map(r => r.night_ln_rmssd), color: "var(--rec)", name: "ln RMSSD", dots: true}], {h: 120, label: "夜间 ln RMSSD"}) : "") +
      metrics([["有数据天数", `${a.days_with_series || 0} / ${a.days_needed}`], ["与 Apple SDNN 相关", isNum(a.r_sdnn_apple) ? fx(a.r_sdnn_apple, 2) : "–"], ["差值中位", show(a.median_abs_diff_ms, " ms", 1)]]) +
      `<p class="muted">${esc(d.note || "")}</p>`;
    return card("x-beats", "夜间 HRV（逐拍心跳）", body);
  }

  // continuous colour of a 0..100 reading: teal when calm, through amber, to red
  const heat = v => `hsl(${Math.round(175 - 1.75 * Math.max(0, Math.min(100, v)))}, 68%, 46%)`;
  const span = m => !isNum(m) || !m ? "0 分" : m < 60 ? `${fx(m)} 分` : `${Math.floor(m / 60)} 小时${m % 60 ? ` ${m % 60} 分` : ""}`;
  const hhmm = iso => new Intl.DateTimeFormat("zh-CN", {timeZone: "Asia/Hong_Kong", hour: "2-digit", minute: "2-digit", hourCycle: "h23"}).format(new Date(iso));

  function tensionCard(d) {
    if (!d || d.__error) return failed(d, "x-tension", "压力");
    const name = esc(d.name || "压力"), cur = d.current;
    if (!(d.series || []).length || !cur) return card("x-tension", name, `<p class="empty">${d.status === "insufficient_baseline" ? "静息心率记录不够，暂时算不出。" : "今天还没有安静时段的心率数据。"}</p><p class="muted">${esc(d.note || "")}</p>`);
    const dot = `<i class="x-heat-dot" style="background:${heat(cur.score)}"></i>`;
    const reading = cur.stale ? `<p class="advice-summary">数据未同步</p><p class="muted">最近读数截至 ${hhmm(cur.as_of)}：${fx(cur.score)}</p>`
      : `<p class="advice-summary x-now">${dot}${fx(cur.score)}<span class="unit"> / 100</span></p><p class="muted">截至 ${hhmm(cur.as_of)}（香港时间）</p>`;
    const W = 960, total = 1440 / (d.slot_minutes || 5), w = W / total;
    const bars = d.series.map((s, i) => {
      const x = (i * w).toFixed(2), wide = (w + .3).toFixed(2);
      if (s.state === "quiet") { const h = 4 + s.score * .6; return `<rect class="x-q" x="${x}" y="${(68 - h).toFixed(1)}" width="${wide}" height="${h.toFixed(1)}" fill="${heat(s.score)}"/>`; }
      if (s.state === "exercise") return `<rect class="x-ex" x="${x}" y="4" width="${wide}" height="64" fill="var(--z1)" opacity=".55"/>`;
      if (s.state === "recovery") return `<rect class="x-rec" x="${x}" y="26" width="${wide}" height="42" fill="var(--recovering)" opacity=".45"/>`;
      if (s.state === "sleep") return `<rect x="${x}" y="62" width="${wide}" height="6" fill="var(--sleep)" opacity=".5"/>`;
      return "";
    }).join("");
    const m = d.band_minutes || {}, other = d.other_minutes || {};
    const body = reading + `<svg class="x-timeline" viewBox="0 0 ${W} 78" preserveAspectRatio="none" role="img" aria-label="今日${name}时间线">${bars}</svg>
      <div class="x-hours"><span>00:00</span><span>06:00</span><span>12:00</span><span>18:00</span><span>24:00</span></div>
      <div class="x-scale" aria-hidden="true"></div><div class="x-hours"><span>0 放松</span><span>50</span><span>100 高</span></div>
      <div class="legend"><span><i style="background:var(--z1)"></i>运动</span><span><i style="background:var(--recovering)"></i>运动后恢复</span><span><i style="background:var(--sleep)"></i>睡眠</span></div>` +
      metrics([["平均", show(d.average, "")], ["最高", show(d.peak, "")], ["50 以上", span((m.moderate || 0) + (m.high || 0))]]) +
      `<p class="muted">运动 ${span(other.exercise)} · 运动后恢复 ${span(other.recovery)} · 活动中不计 ${span(other.active)}${isNum(d.coverage) ? ` · 覆盖 ${fx(d.coverage * 100)}%` : ""}</p><p class="muted">${esc(d.note || "")}</p>`;
    return card("x-tension", name, body);
  }

  async function handle(t) {
    const act = t.dataset.act, host = t.closest(".card"), error = host?.querySelector("[data-x-error]");
    let request;
    if (act === "x-bed-save") request = ["sleep/bedtime-settings", {method: "PUT", body: {enabled: host.querySelector("[data-bed-enabled]").checked, time: host.querySelector("[data-bed-time]").value}}];
    else if (act === "x-plan-generate") request = ["training-plan/generate", {method: "POST"}];
    else if (act === "x-plan-push") {
      if (!confirm(`把 ${t.dataset.date} 的课推送到 intervals.icu 日历？`)) return;
      request = ["training-plan/push", {method: "POST", body: {date: t.dataset.date, content_hash: t.dataset.hash}}];
    } else if (act === "x-plan-withdraw") {
      if (!confirm(`从日历撤回 ${t.dataset.date} 由本系统推送的课？`)) return;
      request = ["training-plan/withdraw", {method: "POST", body: {date: t.dataset.date}}];
    } else if (act === "x-ftp-confirm") {
      if (!confirm(`把 FTP 改为 ${t.dataset.watts} W？训练区间会跟着变。`)) return;
      request = ["power/ftp-confirm", {method: "POST", body: {watts: Number(t.dataset.watts)}}];
    } else return;
    if (t.disabled) return;
    t.disabled = true;
    if (error) error.textContent = "";
    try { await c.api(...request); c.refresh(); }
    catch (e) {
      t.disabled = false;
      const why = {confirmation_requires_signed_in_user: "需要用邮箱登录后才能确认，请刷新页面重新登录。", calendar_push_not_configured: "日历推送还没开启。", draft_changed: "草稿已变化，请刷新。", brake_active: "今天触发了刹车，这节课不能推送。", no_matching_suggestion: "建议已变化，请刷新。"}[e.detail];
      if (error) error.textContent = why || "操作失败，请重试。";
    }
  }
  return {beatsCard, tensionCard, alertBanner, bedtimeCard, planCard, ridePanel, fuelingCard, powerCard, weeklyCard, temperatureCard, handle};
}
global.PHHExtras = {make};
})(globalThis);
