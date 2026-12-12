// Plant view: the teammate's globe (../globes/globes.js) driven by /api/plant.
// Hamburg plant, Suppliers, ports, and each Shipment on its origin -> destination arc, its dot placed by
// the API's date progress between etd and eta (last_lat/last_lon are not trusted).
import * as THREE from "three";
import { nightEarth, latLon } from "../globes/globes.js";
import { api, filterSupplier, coverRisk } from "./app.js";

const RISK = { high: "#f0545c", medium: "#e3a23b", low: "#c9d1e0", none: "#5d6575" };
const ACCENT = "#7b8cff";
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => `&#${c.charCodeAt(0)};`);
const fmtDate = (iso) => iso ? new Date(iso + "T12:00:00").toLocaleDateString("en-GB", { day: "numeric", month: "short" }) : "–";

const el = document.getElementById("globe");
let g, layer, picks = [], comets = [], labels = [], tip, hover = null;

const disc = (() => {
  const c = document.createElement("canvas"); c.width = c.height = 64;
  const x = c.getContext("2d");
  x.fillStyle = "#fff"; x.beginPath(); x.arc(32, 32, 26, 0, Math.PI * 2); x.fill();
  return new THREE.CanvasTexture(c);
})();
const glow = (() => {
  const c = document.createElement("canvas"); c.width = c.height = 64;
  const x = c.getContext("2d"), grd = x.createRadialGradient(32, 32, 0, 32, 32, 32);
  grd.addColorStop(0, "rgba(255,255,255,1)"); grd.addColorStop(0.25, "rgba(255,255,255,.55)"); grd.addColorStop(1, "rgba(255,255,255,0)");
  x.fillStyle = grd; x.fillRect(0, 0, 64, 64);
  return new THREE.CanvasTexture(c);
})();

function points(list, size, map = disc, extra = {}) {
  const geo = new THREE.BufferGeometry()
    .setAttribute("position", new THREE.Float32BufferAttribute(list.flatMap((p) => p.pos.toArray()), 3))
    .setAttribute("color", new THREE.Float32BufferAttribute(list.flatMap((p) => new THREE.Color(p.color).toArray()), 3));
  return new THREE.Points(geo, new THREE.PointsMaterial({ size, sizeAttenuation: false, map, vertexColors: true,
    transparent: true, depthWrite: false, alphaTest: 0.02, ...extra }));
}

// great circle lifted off the surface, same profile as routeGlobe's lanes
function arcPoints(a, b, lift = 0) {
  const A = latLon(a.lat, a.lon), B = latLon(b.lat, b.lon), ang = A.angleTo(B), n = Math.max(8, Math.round(ang * 60));
  return Array.from({ length: n + 1 }, (_, i) => {
    const s = i / n;
    return A.clone().lerp(B, s).normalize().multiplyScalar(1.004 + Math.sin(Math.PI * s) * (0.02 + ang * (0.11 + lift)));
  });
}
const line = (pts, color, opacity) => new THREE.Line(new THREE.BufferGeometry().setFromPoints(pts),
  new THREE.LineBasicMaterial({ color, transparent: true, opacity, depthWrite: false }));
const along = (pts, t) => {
  const f = Math.max(0, Math.min(1, t)) * (pts.length - 1), i = Math.min(pts.length - 2, Math.floor(f));
  return pts[i].clone().lerp(pts[i + 1], f - i);
};

function init() {
  g = nightEarth(el, { spin: 0.012, tilt: 0.5, lon: 62 });
  el.prepend(g.canvas);
  tip = document.createElement("div");
  tip.className = "tip"; tip.hidden = true; el.appendChild(tip);

  let downAt = null;
  g.canvas.addEventListener("pointerdown", (e) => (downAt = [e.clientX, e.clientY]));
  g.canvas.addEventListener("pointermove", (e) => pick(e));
  g.canvas.addEventListener("pointerleave", () => { hover = null; tip.hidden = true; g.hold = false; });
  g.canvas.addEventListener("pointerup", (e) => {
    if (!downAt || Math.hypot(e.clientX - downAt[0], e.clientY - downAt[1]) > 4) return;
    const s = hover?.supplier;
    if (s) filterSupplier(s.supplier_id, s.name);
  });
  g.onFrame((dt, time) => {
    for (const c of comets) {
      const f = (time * 0.22 + c.phase) % 1;
      c.obj.position.copy(along(c.pts, f * c.end));
      c.obj.material.opacity = 0.9 * Math.sin(Math.PI * f);
    }
    placeLabels();
  });
}

// screen position of a globe-local point, or null when it is on the far side
const v = new THREE.Vector3(), cam = new THREE.Vector3();
function screen(local) {
  g.globe.updateMatrixWorld();
  v.copy(local).applyMatrix4(g.globe.matrixWorld);
  g.camera.getWorldPosition(cam);
  if (v.clone().normalize().dot(cam.clone().sub(v).normalize()) < 0.08) return null;
  v.project(g.camera);
  return { x: (v.x + 1) / 2 * el.clientWidth, y: (1 - v.y) / 2 * el.clientHeight };
}

// labels follow their marker; flip left near the right edge and stack instead of overlapping
function placeLabels() {
  const placed = [], W = el.clientWidth;
  const shown = labels.map((l) => ({ l, p: screen(l.pos) })).filter((x) => {
    x.l.el.style.visibility = x.p ? "visible" : "hidden";
    return x.p;
  }).sort((a, b) => a.p.y - b.p.y);
  for (const { l, p } of shown) {
    const w = l.el.offsetWidth, h = l.el.offsetHeight;
    const left = p.x + 10 + w > W - 8;
    const x = left ? p.x - 10 - w : p.x + 10;
    let y = p.y - h / 2;
    for (const b of placed) if (x < b.x + b.w && x + w > b.x && y < b.y + b.h && y + h > b.y) y = b.y + b.h + 2;
    placed.push({ x, y, w, h });
    l.el.style.transform = `translate(${x.toFixed(1)}px, ${y.toFixed(1)}px)`;
  }
}

function pick(e) {
  const r = el.getBoundingClientRect(), mx = e.clientX - r.left, my = e.clientY - r.top;
  let best = null, bd = 14;
  for (const p of picks) {
    const s = screen(p.pos);
    if (!s) continue;
    const d = Math.hypot(s.x - mx, s.y - my) - (p.supplier || p.plant ? 3 : 0);
    if (d < bd) { bd = d; best = p; }
  }
  hover = best;
  g.hold = !!best;
  g.canvas.style.cursor = best?.supplier ? "pointer" : "grab";
  tip.hidden = !best;
  if (best) {
    tip.innerHTML = best.tip;
    const right = mx > el.clientWidth - 280;
    tip.style.left = `${right ? mx - tip.offsetWidth - 14 : mx + 14}px`;
    tip.style.top = `${my + 12}px`;
  }
}

function addLabel(pos, html, cls, onClick) {
  const d = document.createElement("button");
  d.className = "glabel " + cls; d.innerHTML = html;
  if (onClick) d.addEventListener("click", onClick); else d.tabIndex = -1;
  el.appendChild(d);
  labels.push({ el: d, pos });
}

function draw(data) {
  if (layer) {
    g.globe.remove(layer);
    layer.traverse((o) => { o.geometry?.dispose(); o.material?.dispose(); });
  }
  labels.forEach((l) => l.el.remove());
  layer = new THREE.Group(); picks = []; comets = []; labels = [];
  g.globe.add(layer);

  const empty = document.getElementById("plant-empty");
  empty.hidden = !!(data.plant || data.suppliers.length);
  empty.innerHTML = `<b>No plant or Supplier data yet</b><span>Sync Acme's data to see Shipments on the globe.</span>`;

  const plant = data.plant;
  const sup = Object.fromEntries(data.suppliers.map((s) => [s.supplier_id, s]));
  const dots = [], heads = [];

  // Shipments: dim full lane, brighter travelled part, dot at today's position
  const lanes = {};
  for (const sh of data.shipments) {
    const from = sh.origin_port, to = sh.destination_port;
    if (from?.lat == null || to?.lat == null) continue;
    const key = `${from.code}-${to.code}`, k = (lanes[key] = (lanes[key] ?? -1) + 1);
    const pts = arcPoints(from, to, k * 0.004);
    const color = RISK[sh.risk] || RISK.none;
    const arrived = sh.progress === 1 || /arriv|deliver/.test(sh.status);
    const t = arrived ? 1 : sh.status === "booked" ? 0 : sh.progress ?? 0;
    layer.add(line(pts, color, 0.16));
    if (t > 0) layer.add(line(pts.slice(0, Math.max(2, Math.round(t * (pts.length - 1)) + 1)), color, 0.6));
    const pos = along(pts, t);
    dots.push({ pos, color: sh.status === "booked" ? RISK.none : color });
    if (t > 0 && t < 1) {
      const c = new THREE.Sprite(new THREE.SpriteMaterial({ map: glow, color, transparent: true, depthWrite: false, blending: THREE.AdditiveBlending }));
      c.scale.setScalar(0.03); layer.add(c);
      comets.push({ obj: c, pts, end: t, phase: Math.random() });
    }
    const s = sup[sh.supplier_id];
    picks.push({ pos, supplier: s, tip: `<div class="tt"><b>${esc(sh.shipment_id)}</b><span class="muted">${esc(sh.mode)} · ${esc(sh.status.replaceAll("_", " "))}</span></div>
      <div>${esc(from.name)} → ${esc(to.name)}</div>
      <div class="muted">ETD ${fmtDate(sh.etd)} · ETA ${fmtDate(sh.eta)}${sh.progress != null ? ` · ${Math.round(sh.progress * 100)}% of the way` : ""}</div>
      <div class="muted">${esc(s?.name || sh.supplier_id || "")} · ${esc(sh.material_ids.join(", "))}</div>
      <div class="${sh.open_cases ? "risk-" + esc(sh.risk) : "muted"}">${sh.open_cases} open case${sh.open_cases === 1 ? "" : "s"} on these Parts</div>` });
    if (plant && Math.hypot(to.lat - plant.lat, to.lon - plant.lon) > 1) layer.add(line(arcPoints(to, plant), "#8792a8", 0.22));
  }

  // ports: small neutral marks
  const ports = data.ports.filter((p) => p.lat != null && p.code !== plant?.id);
  for (const p of ports) {
    const pos = latLon(p.lat, p.lon, 1.005);
    heads.push({ pos, color: "#6b7385" });
    picks.push({ pos, tip: `<div class="tt"><b>${esc(p.name)}</b><span class="muted">${esc(p.code)}</span></div>` });
  }
  layer.add(points(heads, 4));
  layer.add(points(dots, 7));

  // suppliers: risk-coloured ring + label, click filters the case board
  const sups = data.suppliers.filter((s) => s.lat != null && s.lon != null);
  layer.add(points(sups.map((s) => ({ pos: latLon(s.lat, s.lon, 1.006), color: RISK[s.risk] || RISK.none })), 10));
  for (const s of sups) {
    const pos = latLon(s.lat, s.lon, 1.006);
    const tipHtml = `<div class="tt"><b>${esc(s.name)}</b><span class="muted">${esc(s.city || "")} ${esc(s.country)}</span></div>
      <div class="${s.open_cases ? "risk-" + esc(s.risk) : "muted"}">${s.open_cases} open case${s.open_cases === 1 ? "" : "s"}</div>
      <div class="muted">${esc(s.contact_name)} · ${esc(s.language)} · lead time ${s.lead_time_days ?? "–"} d</div><div class="hint">Click to filter the case board</div>`;
    picks.push({ pos, supplier: s, tip: tipHtml });
    addLabel(pos, `${esc(s.name)}${s.open_cases ? `<span class="n risk-${esc(s.risk)}">${s.open_cases}</span>` : ""}`, "sup",
      () => filterSupplier(s.supplier_id, s.name));
  }

  if (plant) {
    const pos = latLon(plant.lat, plant.lon, 1.007);
    layer.add(points([{ pos, color: ACCENT }], 22, glow, { blending: THREE.AdditiveBlending }));
    layer.add(points([{ pos, color: "#ffffff" }], 6));
    picks.push({ pos, plant: true, tip: `<div class="tt"><b>${esc(plant.name)}</b><span class="muted">${esc(plant.city)}</span></div><div class="muted">Where every Part is needed</div>` });
    addLabel(pos, esc(plant.name), "hq");
  }

  const st = (k) => data.shipments.filter((s) => s.status === k).length;
  document.getElementById("globe-head").innerHTML = `
    <div class="gh-title">${esc(plant?.name || "Plant")}<span class="muted"> · ${fmtDate(data.today)}</span></div>
    <div class="gh-stats"><span><b>${data.shipments.length}</b> Shipments</span><span><b>${st("in_transit")}</b> in transit</span>
      <span><b>${st("booked")}</b> booked</span><span><b>${data.shipments.filter((s) => /arriv/.test(s.status)).length}</b> arrived</span>
      <span><b>${data.suppliers.length}</b> Suppliers</span></div>`;
  renderStock(data.stock);
}

function renderStock(stock) {
  const box = document.getElementById("stock");
  if (!stock.length) { box.innerHTML = `<div class="note">No Stock records yet.</div>`; return; }
  const max = Math.min(40, Math.max(14, ...stock.map((s) => Math.max(s.days_of_cover ?? 0, s.safety_days ?? 0))));
  const pct = (x) => `${Math.min(100, (x / max) * 100)}%`;
  box.innerHTML = stock.map((s) => {
    const d = s.days_of_cover, risk = coverRisk(d);
    return `<div class="bar" title="${esc(s.material_id)} · usable ${esc(s.usable_qty)} · need ${esc(s.daily_need)}/day${s.safety_qty != null ? ` · safety ${esc(s.safety_qty)}` : ""}">
      <div class="t"><span class="name">${esc(s.description || s.material_id)}</span>
        <span class="num">${d == null ? `<span class="muted">not in plan</span>` : `<b class="risk-${risk}">${d.toFixed(1)}</b> d`}${s.open_cases ? `<span class="cases">${s.open_cases}</span>` : ""}</span></div>
      <div class="track">${d != null ? `<div class="fill ${risk}" style="width:${pct(d)}"></div>` : ""}
        ${s.safety_days != null ? `<div class="safe" style="left:${pct(s.safety_days)}" title="safety ${s.safety_days.toFixed(1)} d"></div>` : ""}</div>
    </div>`;
  }).join("");
}

export async function show() {
  if (!g) init();
  try { draw(await api("/api/plant")); }
  catch (e) {
    const empty = document.getElementById("plant-empty");
    empty.hidden = false;
    empty.innerHTML = `<b>Could not load the plant</b><span>${esc(e.message)}</span>`;
  }
}
