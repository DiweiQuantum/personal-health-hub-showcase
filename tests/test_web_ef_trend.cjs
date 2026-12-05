/* Synthetic contract test for the compact EF card. Run: node tests/test_web_ef_trend.cjs */
"use strict";
const fs = require("fs");
const path = require("path");
const file = path.join(__dirname, "../backend/app/web/app.js");
const src = fs.readFileSync(file, "utf8");
const start = src.indexOf("function efTrendCard(");
const end = src.indexOf("\npages.trends", start);
if (start < 0 || end < 0) throw new Error("efTrendCard was not found");
const fn = src.slice(start, end);
const esc = s => String(s == null ? "" : s).replace(/[&<>\"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;","\"":"&quot;","'":"&#39;"}[c]));
const isNum = v => typeof v === "number" && isFinite(v);
const fx = (v, d = 0) => isNum(v) ? v.toFixed(d) : "–";
const md2 = s => `${+s.slice(5, 7)}/${+s.slice(8, 10)}`;
const mdCn = s => `${+s.slice(5, 7)}月${+s.slice(8, 10)}日`;
const srcName = s => s || "";
const SPORT = {ride: "骑行"};
const CWS = () => 320;
const lineChart = () => "<svg class=chart></svg>";
const efTrendCard = new Function("esc", "isNum", "fx", "md2", "mdCn", "srcName", "SPORT", "CWS", "lineChart", `${fn}; return efTrendCard;`)(esc, isNum, fx, md2, mdCn, srcName, SPORT, CWS, lineChart);

const sparse = {ef_trend: {status: "ok", run_skip_reason: "no_grade_adjustment", series: [{sport: "ride", activity_type: "ride", stream_source: "l2", points: [
  {date: "2026-01-01", median_ef: 2, n: 2, total: 4, coverage: .5},
  {date: "2026-01-03", median_ef: 3, n: 1, total: 4, coverage: .25}
]}]}};
const sparseHtml = efTrendCard(sparse);
if (!sparseHtml.includes("3 次合格骑行") || !sparseHtml.includes("缺少坡度校正") || sparseHtml.includes("svg")) throw new Error("sparse fixture rendered a trend or omitted the run-skip reason");

const chosen = {ef_trend: {status: "ok", series: [
  {sport: "ride", activity_type: "run", stream_source: "z", points: [{date: "2026-01-01", median_ef: 1, n: 3, total: 4, coverage: .75}]},
  {sport: "ride", activity_type: "ride", stream_source: "a", points: [
    {date: "2026-01-01", median_ef: 2, n: 3, total: 4, coverage: .75},
    {date: "2026-01-02", median_ef: 2.1, n: 4, total: 5, coverage: .8}
  ]}
]}};
const html = efTrendCard(chosen);
if (!html.includes("2 个可用日") || !html.includes("3/4") || !html.includes("80%") || !html.includes("自定义／未验证")) throw new Error("valid fixture did not select/display the expected group");
console.log("web EF sparse/selection fixtures: ok");
