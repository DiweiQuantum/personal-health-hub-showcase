"use strict";
/* Standalone P2 widget. Base map: AMap JS API 2.0 when the hub has a key for it, drawn inside a sandboxed frame that
   has no access to this page (only masked lines, their colours and the AMap key pair are posted to it), otherwise the optional
   local PMTiles file, otherwise the track lines alone. No third-party script runs here for AMap. */
(function (global) {
const BASEMAP = "/api/maps/basemap.pmtiles";
const SVG = "http://www.w3.org/2000/svg";
const keys = {
  track: {label:"轨迹"}, power_w: {label:"功率", unit:"W", min:0, max:350},
  heart_rate_bpm: {label:"心率", unit:"bpm", min:70, max:185},
  speed_mps: {label:"速度", unit:"km/h", min:0, max:50, scale:3.6}
};
const primary = "#007fa8", noData = "#72818b";
const assets = [
  ["pmtiles", "https://cdn.jsdelivr.net/npm/pmtiles@4.3.0/dist/pmtiles.js", "sha384-sbRi6hoEcyvy8Ae92XrinfKW1tLhIVWAeyb4DMQF50X4w93ICW9vjK0bHudXP/dJ"],
  ["maplibregl", "https://cdn.jsdelivr.net/npm/maplibre-gl@4.7.1/dist/maplibre-gl.js", "sha384-SYKAG6cglRMN0RVvhNeBY0r3FYKNOJtznwA0v7B5Vp9tr31xAHsZC0DqkQ/pZDmj"],
  [null, "https://cdn.jsdelivr.net/npm/maplibre-gl@4.7.1/dist/maplibre-gl.css", "sha384-MinO0mNliZ3vwppuPOUnGa+iq619pfMhLVUXfC4LHwSCvF9H+6P/KO4Q7qBOYV5V"]
];
const valid = Number.isFinite;
const el = (tag, cls, text) => {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text != null) node.textContent = text;
  return node;
};
const svgEl = (tag, attributes) => {
  const node = document.createElementNS(SVG, tag);
  Object.entries(attributes).forEach(([k,v]) => node.setAttribute(k, v));
  return node;
};
const fromTrack = track => (track.segments || []).filter(part => Array.isArray(part) && part.length > 1 &&
  part.every(p => Array.isArray(p) && valid(p[0]) && valid(p[1]) && Math.abs(p[0]) <= 180 && Math.abs(p[1]) <= 90));
function color(metric, a, b) {
  if (metric === "track") return primary;
  if (!valid(a) || !valid(b)) return noData;
  const {min,max,scale=1} = keys[metric];
  const t = Math.min(1, Math.max(0, ((a+b)*scale/2-min)/(max-min)));
  return `hsl(${Math.round(212*(1-t))}, 82%, 40%)`;
}
function edges(segments, metric, fields) {
  const index = fields.indexOf(metric), out = [];
  for (const part of segments) {
    for (let i=1; i<part.length; i++) {
      const a = part[i-1], b = part[i], shade = color(metric, a[index], b[index]);
      const prev = i > 1 ? out[out.length-1] : null;
      if (prev && prev.shade === shade) prev.coords.push(b.slice(0,2));
      else out.push({shade, coords:[a.slice(0,2), b.slice(0,2)]});
    }
  }
  return out;
}
function bounds(segments) {
  const b = [Infinity, Infinity, -Infinity, -Infinity];
  for (const part of segments) for (const [x,y] of part) {
    b[0]=Math.min(b[0],x); b[1]=Math.min(b[1],y); b[2]=Math.max(b[2],x); b[3]=Math.max(b[3],y);
  }
  return b;
}
function geojson(lines) {
  return {type:"FeatureCollection",features:lines.map(({shade,coords}) => ({type:"Feature", properties:{shade},
    geometry:{type:"LineString",coordinates:coords}}))};
}
function fallback(svg, lines, b) {
  const [west,south,east,north] = b;
  const ratio = Math.max(0.001, Math.cos(((south+north)/2)*Math.PI/180));
  const scale = 1/Math.max((east-west)*ratio/288, (north-south)/144, 1e-9);
  svg.replaceChildren(...lines.map(({shade,coords}) => svgEl("polyline", {
    points:coords.map(([x,y]) => `${(160+(x-(west+east)/2)*ratio*scale).toFixed(2)},${(88-(y-(north+south)/2)*scale).toFixed(2)}`).join(" "),
    stroke:shade, fill:"none", "stroke-width":3, "stroke-linecap":"round", "stroke-linejoin":"round"
  })));
}
function loadAsset([name, url, integrity]) {
  if (name && global[name]) return Promise.resolve();
  return new Promise((resolve,reject) => {
    const node = el(name ? "script" : "link");
    node.crossOrigin = "anonymous"; node.referrerPolicy = "no-referrer"; node.integrity = integrity;
    if (name) node.src = url; else {node.rel = "stylesheet"; node.href = url;}
    const timer = setTimeout(() => {node.remove(); reject(Error("map_assets_timeout"));}, 8000);
    node.onload = () => {clearTimeout(timer); resolve();};
    node.onerror = () => {clearTimeout(timer); node.remove(); reject(Error("map_assets_unavailable"));};
    document.head.append(node);
  });
}
let libraries, protocol, archive;
async function sameOrigin(path, opts) {
  const response = await fetch(path, {credentials:"same-origin", cache:"no-store", redirect:"error", ...opts});
  if (!response.ok) throw Error(`map_http_${response.status}`);
  return response;
}
async function loadArchive() {
  // Check availability before fetching any CDN libraries; requests to BASEMAP never carry a bbox.
  await sameOrigin(BASEMAP, {method:"HEAD"});
  libraries ??= Promise.all(assets.map(loadAsset)).catch(e => {libraries=null; throw e;});
  await libraries;
  if (!archive) {
    const url = new URL(BASEMAP, global.location.origin).href;
    archive = new global.pmtiles.PMTiles({getKey:() => url,
      getBytes:async (offset,length,signal) => {
        const response = await sameOrigin(BASEMAP, {headers:{Range:`bytes=${offset}-${offset+length-1}`},signal});
        if (response.status !== 206) throw Error("map_range_required");
        return {data:await response.arrayBuffer(), etag:response.headers.get("etag") || undefined};
      }});
    protocol = new global.pmtiles.Protocol();
    protocol.add(archive);
    global.maplibregl.addProtocol("pmtiles", protocol.tile);
  }
  await archive.getHeader();
  return `pmtiles://${archive.source.getKey()}`;
}
function hex(shade) {                                       // AMap takes hex colours, the metric scale is hsl
  const m = /^hsl\((\d+), (\d+)%, (\d+)%\)$/.exec(shade);
  if (!m) return shade;
  const [h, s, l] = [m[1]/360, m[2]/100, m[3]/100], q = l < .5 ? l*(1+s) : l+s-l*s, p = 2*l-q;
  const channel = t => { t = (t+1)%1; const v = t < 1/6 ? p+(q-p)*6*t : t < .5 ? q : t < 2/3 ? p+(q-p)*(2/3-t)*6 : p;
    return Math.round(v*255).toString(16).padStart(2,"0"); };
  return `#${channel(h+1/3)}${channel(h)}${channel(h-1/3)}`;
}
async function amapConfig() {
  try {
    const config = await (await sameOrigin("/api/maps/config")).json();
    return config.configured && typeof config.key === "string" ? config : null;
  } catch (_) { return null; }
}
// Only these fields ever reach the frame: colour and bare coordinate pairs.
const frameLines = lines => lines.map(({shade, coords}) => ({color:hex(shade), path:coords.map(p => [p[0], p[1]])}));
function amapFrame(config, container, interactive, lines, onComplete, onFail) {
  const frame = el("iframe", "ride-map__frame");
  frame.setAttribute("sandbox", "allow-scripts");            // never allow-same-origin, forms, popups or navigation
  frame.title = "骑行路线底图"; frame.tabIndex = interactive ? 0 : -1;
  let latest = lines, started = false;
  // the frame has no origin, so "*" is the only possible target; it is this frame's own window
  const post = message => frame.contentWindow?.postMessage(message, "*");
  const listen = event => {
    if (event.source !== frame.contentWindow || event.origin !== "null") return;
    const type = event.data?.type;
    if (type === "phh-map-ready" && !started) {
      started = true;
      post({type:"phh-map-init", key:config.key, securityCode:config.security_code, version:config.version, interactive,
        lines:frameLines(latest)});
    } else if (type === "phh-map-complete") onComplete();
    else if (type === "phh-map-error") onFail();
  };
  global.addEventListener("message", listen);
  frame.src = config.frame;
  container.append(frame);
  return {
    draw(next) { latest = next; if (started) post({type:"phh-map-lines", lines:frameLines(next)}); },
    remove() { global.removeEventListener("message", listen); frame.remove(); }};
}
function vectorStyle(url, lines) {
  return {version:8, sources:{local:{type:"vector",url}, ride:{type:"geojson",data:geojson(lines)}}, layers:[
    {id:"background",type:"background",paint:{"background-color":"#f5f1ea"}},
    ...[["landcover","#e1ead8"],["landuse","#e9e8db"],["water","#b4d9e8"],["buildings","#d5ccc4"]].map(([id,hue]) =>
      ({id,type:"fill",source:"local","source-layer":id,paint:{"fill-color":hue}})),
    {id:"roads",type:"line",source:"local","source-layer":"roads",paint:{"line-color":"#baaa94","line-width":1.5}},
    {id:"ride",type:"line",source:"ride",layout:{"line-cap":"round","line-join":"round"},
      paint:{"line-width":4,"line-color":["get","shade"]}}
  ]};
}
const format = (v,n=0) => valid(v) ? v.toFixed(n) : "–";
function comparisonText(route, memberId) {
  return (route.items || []).find(r => r.activity_id === memberId)?.comparison?.text || "暂无可比较的同路线历史。";
}
function renderHistory(host, route, memberId) {
  host.replaceChildren(el("h3",null,"同路线历史"));
  const items = route.items || [];
  host.append(el("p", "ride-map__comparison", comparisonText(route, memberId)));
  if (!items.length) {host.append(el("p",null,"还没有同路线骑行记录。")); return;}
  const wrapper = el("div", "ride-map__table-scroll"), table = el("table", "ride-map__table");
  wrapper.tabIndex = 0;
  wrapper.setAttribute("aria-label", "同路线历史，可横向滚动");
  const columns = ["日期","用时","均速 km/h","均功率 W","NP W","均心率 bpm","效率因子","心率漂移 %","气温 °C","恢复","起床电量","TSB"];
  const header = table.createTHead().insertRow();
  columns.forEach(label => {const th=el("th",null,label); th.scope="col"; header.append(th);});
  const body=table.createTBody();
  for (const r of items) {
    const row=body.insertRow(), fields=[r.date_local || "–",valid(r.duration_s) ? `${Math.round(r.duration_s/60)} 分` : "–",
      format(r.avg_speed_kmh,1),format(r.avg_power_w),format(r.normalized_power_w),format(r.avg_hr_bpm),
      valid(r.efficiency_factor) ? `${format(r.efficiency_factor,2)} ${r.ef_unit}` : "–", format(r.hr_drift_pct,1),
      format(r.temperature_c,1),format(r.recovery_score),format(r.wake_energy),format(r.tsb,1)];
    fields.forEach(v => {row.insertCell().textContent=v;});
  }
  wrapper.append(table); host.append(wrapper);
}
function mount(host, activityId, {basemap=true, history=true, preview=false} = {}) {
  if (!/^\d+$/.test(String(activityId))) throw TypeError("invalid_activity_id");
  const abort = new AbortController();
  let map, disposed = false, watchdog;
  const status = el("p", "ride-map__status", "正在读取骑行轨迹…");
  status.setAttribute("aria-live","polite");
  host.classList.add("ride-map");
  host.replaceChildren(status);
  const alive = () => !disposed && host.isConnected;
  const read = async url => (await sameOrigin(url,{signal:abort.signal})).json();
  function dispose() {
    disposed=true; abort.abort(); clearTimeout(watchdog); map?.remove(); map=null;
  }
  const ready = (async () => {
    const amap = basemap ? await amapConfig() : null;
    let track;
    try {track=await read(`/api/activities/${activityId}/track${amap ? "?display=amap" : ""}`);} catch (_) {
      if (alive()) {
        status.textContent="骑行轨迹暂不可用。";
        if (history) host.append(el("p", "ride-map__comparison", "同路线历史暂不可用。"));
      }
      return;
    }
    if (!alive()) return;
    const segments = fromTrack(track);
    // what AMap draws: converted points; without them (no boundary data) AMap is not used
    const shifted = amap && Array.isArray(track.display_segments) ? fromTrack({segments:track.display_segments}) : [];
    if (!segments.length) status.textContent=track.reason === "no_visible_track" ? "轨迹太短，隐私遮罩后没有可显示的路段。" : "这次骑行没有可显示的轨迹。";
    let mapTask;
    if (segments.length && preview) {
      const stage = el("div", "ride-map__stage ride-map__stage--preview");
      const svg = svgEl("svg", {viewBox:"0 0 320 176", role:"img", "aria-label":"遮罩后的骑行路线缩图"});
      fallback(svg, edges(segments, "track", []), bounds(segments));
      stage.append(svg); host.append(stage);
      status.textContent = track.mask_m > 0 ? `轨迹两端各隐藏 ${track.mask_m} 米。` : "仅显示轨迹。";
      if (shifted.length) {
        const canvas = el("div","ride-map__canvas ride-map__canvas--still"); stage.append(canvas);
        const drop = () => { clearTimeout(watchdog); map?.remove(); map = null; canvas.remove(); };      // the drawn lines stay
        mapTask = new Promise(resolve => {
          map = amapFrame(amap, canvas, false, edges(shifted, "track", []), () => {
            if (alive() && map) { clearTimeout(watchdog); canvas.classList.add("ride-map__canvas--ready"); svg.setAttribute("aria-hidden","true"); }
            resolve();
          }, () => { drop(); resolve(); });
          watchdog = setTimeout(() => { drop(); resolve(); }, 8000);
        });
      }
    } else if (segments.length) {
      const fields=track.point_fields || [], b=bounds(segments), stage=el("div","ride-map__stage"),
        svg=svgEl("svg",{viewBox:"0 0 320 176",role:"img","aria-label":"遮罩后的骑行路线"}),
        canvas=el("div","ride-map__canvas"), controls=el("label","ride-map__controls","着色："), select=el("select"), legend=el("span","ride-map__legend");
      const update = () => {
        const lines=edges(segments,select.value,fields), k=keys[select.value];
        fallback(svg,lines,b);
        if (map?.draw) map.draw(edges(shifted,select.value,fields)); else map?.getSource("ride")?.setData(geojson(lines));
        legend.textContent=k.unit ? ` 蓝色 ${k.min} → 红色 ${k.max} ${k.unit}；灰色：无数据` : "";
        return lines;
      };
      for (const [key,k] of Object.entries(keys)) {
        const index=fields.indexOf(key);
        if (key === "track" || (index >= 0 && segments.some(part => part.some(p => valid(p[index]))))) {
          const option=el("option",null,k.label); option.value=key; select.append(option);
        }
      }
      select.addEventListener("change",update); controls.append(select,legend);
      stage.append(svg,canvas); host.append(controls,stage);
      const attribution=el("p","ride-map__attribution");
      for (const [label,url] of [["© OpenStreetMap","https://www.openstreetmap.org/copyright"],["Protomaps","https://protomaps.com/"]]) {
        const a=el("a",null,label); a.href=url; a.rel="noreferrer"; a.referrerPolicy="no-referrer";
        attribution.append(a,document.createTextNode("  "));
      }
      attribution.hidden=true; host.append(attribution);
      const mask=track.mask_m > 0 ? `两端各隐藏 ${track.mask_m} 米。` : "";
      update(); status.textContent=mask + "仅显示轨迹。";
      const hideMap = () => {
        clearTimeout(watchdog);
        const previous=map; map=null; canvas.classList.remove("ride-map__canvas--ready"); attribution.hidden=true;
        svg.removeAttribute("aria-hidden"); status.textContent=mask + "底图不可用，仅显示轨迹。";
        previous?.remove();
      };
      if (shifted.length) mapTask=new Promise(resolve => {
        map=amapFrame(amap,canvas,true,edges(shifted,select.value,fields), () => {
          if (alive() && map) {
            clearTimeout(watchdog); canvas.classList.add("ride-map__canvas--ready"); svg.setAttribute("aria-hidden","true"); status.textContent=mask;
          }
          resolve();
        }, () => {if (alive()) hideMap(); resolve();});
        watchdog=setTimeout(() => {if (alive() && map) hideMap(); resolve();}, 8000);
      });
      else if (basemap) mapTask=loadArchive().then(url => {
        if (!alive()) return;
        map=new global.maplibregl.Map({container:canvas,style:vectorStyle(url,update()), attributionControl:false,
          renderWorldCopies:false,scrollZoom:false,fitBoundsOptions:{padding:26,maxZoom:15},
          bounds:[[b[0],b[1]],[b[2],b[3]]]});
        map.on("error", () => {if (map) hideMap();});
        watchdog=setTimeout(() => {if (map) hideMap();}, 8000);
        map.once("load", () => {
          if (!alive() || !map) return;
          clearTimeout(watchdog); update(); attribution.hidden=false;
          canvas.classList.add("ride-map__canvas--ready"); svg.setAttribute("aria-hidden","true"); status.textContent=mask;
        });
      }).catch(() => {if (alive()) hideMap();});
    }
    if (history && track.route_id != null) {
      const details=el("section","ride-map__history");
      details.append(el("p",null,"正在读取同路线历史…")); host.append(details);
      try {
        const route=await read(`/api/routes/${encodeURIComponent(track.route_id)}`);
        if (alive()) {
          if (preview) details.replaceChildren(el("p", "ride-map__comparison", comparisonText(route, track.member_activity_id)));
          else renderHistory(details,route,track.member_activity_id);
        }
      } catch (_) {if (alive()) details.textContent="同路线历史暂不可用。";}
    } else if (history) host.append(el("p", "ride-map__comparison", "暂无可比较的同路线历史。"));
    await mapTask;
  })();
  return {dispose,ready};
}
const api = {mount};
if (typeof module !== "undefined" && module.exports) module.exports={...api,edges,bounds,vectorStyle,hex};
else global.PHHRideMap=api;
})(globalThis);
