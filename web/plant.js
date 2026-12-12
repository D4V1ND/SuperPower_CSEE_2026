// The globe: the plant, every Supplier with coordinates, the ports on their routes and each Shipment at its last
// reported position (the teammate's globe, ../globes/globes.js, driven by /api/plant and /api/parts).
// Hover a marker for the facts that matter. Click it, or pick it in the sidebar, and the camera flies in while the
// panel on the right shows that location's overview. Esc or the close button flies back out.
import * as THREE from "three";
import { routeGlobe, latLon } from "../globes/globes.js";
import { api, filterSupplier, openCase, getCases, runOutRisk, daysTo, srcLink, setDash, showTab } from "./app.js";

const RISK = { high: "#c0503f", medium: "#b7791f", low: "#8a948f", none: "#bdb6a8" }; // same values as style.css
const ACCENT = "#5e9a82", SHIP = "#2f4a3e", PORT = "#6b7176", INK = "#1f2a24";
// light globe for the cream page: warm paper ocean, deep-green land dots, soft sage rim and halo
const PALETTE = { ocean: "#f3efe5", rim: "#cfe0d6", halo: "#a9cbbd", land: ["#2d3436", "#1f2a24"], landAlpha: 0.5 };
const ZOOM = { plant: 2.1, supplier: 2.3, port: 2.7, ship: 2.7 };
const RISK_TEXT = { high: "Line Stopper", medium: "Runs out within 14 days", low: "Run-out later" };
const TRIGGER = { line_stopper: "Line Stopper", late_confirmation: "No confirmation", shipment_delay: "Shipment late",
  price_diff: "Price differs", qty_diff: "Quantity differs", data_mismatch: "Data mismatch" };
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => `&#${c.charCodeAt(0)};`);
const fmtDate = (iso) => iso ? new Date(String(iso).slice(0, 10) + "T12:00:00").toLocaleDateString("en-GB", { day: "numeric", month: "short" }) : "–";
const words = (s) => String(s || "").replaceAll("_", " ");
const plural = (n, one, many = one + "s") => `${n} ${n === 1 ? one : many}`;
const money = (n, cur) => n == null ? "–" : `${Number(n).toLocaleString("en-GB", { maximumFractionDigits: 2 })} ${cur || ""}`.trim();
// what a Supplier's risk chip says: the worst open case, or just that cases are open when we have no run-out for them
const chip = (d) => d.open_cases ? (RISK_TEXT[d.risk] || "Open cases") : "No open cases";
const chipLevel = (d) => d.open_cases ? (d.risk === "none" ? "low" : d.risk) : "none";

const el = document.getElementById("globe");
const dossier = document.getElementById("dossier");
let g, layer, ring, hoverRing, tip;
let shipSprites = [], geoLabels = [];   // country and continent names on the globe   // [material, base size] for the Shipment badges and glyphs, scaled with the zoom
let data = null, parts = [], places = [], byKey = new Map(), legs = [], labels = [], related = new Map();
let hover = null, focusKey = null;

const sprite = (draw) => {
  const c = document.createElement("canvas"); c.width = c.height = 96;
  draw(c.getContext("2d")); return new THREE.CanvasTexture(c);
};
const disc = sprite((x) => { x.fillStyle = "#fff"; x.beginPath(); x.arc(48, 48, 38, 0, Math.PI * 2); x.fill(); });
const glow = sprite((x) => {
  const grd = x.createRadialGradient(48, 48, 0, 48, 48, 48);
  grd.addColorStop(0, "rgba(255,255,255,1)"); grd.addColorStop(0.25, "rgba(255,255,255,.55)"); grd.addColorStop(1, "rgba(255,255,255,0)");
  x.fillStyle = grd; x.fillRect(0, 0, 96, 96);
});
// how a Shipment travels, as a white silhouette the marker colour tints; an unknown mode stays a dot.
// Plane and truck: Font Awesome Free (fontawesome.com, CC BY 4.0). Ship: "Cargo ship" by Delapouite (game-icons.net, CC BY 3.0).
const MODE_SHAPE = {
  air: { box: [576, 512], d: "M482.3 192c34.2 0 93.7 29 93.7 64c0 36-59.5 64-93.7 64H365.7L265.2 495.9c-5.7 10-16.3 16.1-27.8 16.1h-56.2c-10.6 0-18.3-10.2-15.4-20.4l49-171.6H112l-43.2 57.6c-3 4-7.8 6.4-12.8 6.4H14c-7.8 0-14-6.3-14-14c0-1.3.2-2.6.5-3.9L32 256L.5 145.9c-.4-1.3-.5-2.6-.5-3.9c0-7.8 6.3-14 14-14h42c5 0 9.8 2.4 12.8 6.4L112 192h102.9l-49-171.6c-3-10.2 4.7-20.4 15.3-20.4h56.2c11.5 0 22.1 6.2 27.8 16.1L365.7 192z" },
  sea: { box: [512, 512], d: "M80 23v18h23v14h18V41h23V23zm-8.2 50L42.38 279H135V144.5H95.5v-49H135V73zM185 137v46h78v-46zm96 0v46h78v-46zm96 0v46h78v-46zm-192 64v46h78v-46zm96 0v46h78v-46zm96 0v46h78v-46zm-192 64v46h78v-46zm96 0v46h19.3l32-32H359v-14zm96 0v14h78v-14zM27.22 297l24.11 108.5C76.75 398.1 105.7 391 128 391c24.2 0 46.2 8.6 67.2 16.6s41 15.4 60.8 15.4s39.8-7.4 60.8-15.4c19-7.2 38.9-15 60.5-16.4l-44.1-14.7l5.6-17l36.2 12V345h-17v-18h17v-30h-35.3l-32 32H154.4l-16-32zM393 297v30h17v18h-17v26.5l36.2-12l5.6 17l-44 14.7c12.1.7 25.7 3.1 39.4 6.2c5.4-7.1 10.8-15.3 16.1-24c14.9-24.9 28.2-53.9 36.8-76.4zM128 407c-24.2 0-56.26 8.3-83.09 16.4c-10.02 3-19.26 6-26.91 8.7v19c8.36-3 19.57-6.7 32.11-10.5C76.28 432.7 108.2 425 128 425s39.8 7.4 60.8 15.4s43 16.6 67.2 16.6s46.2-8.6 67.2-16.6s41-15.4 60.8-15.4s51.7 7.7 77.9 15.6c12.5 3.8 23.7 7.5 32.1 10.5v-19c-7.7-2.6-16.9-5.7-26.9-8.7c-26.8-8.1-58.9-16.4-83.1-16.4s-46.2 8.6-67.2 16.6s-41 15.4-60.8 15.4s-39.8-7.4-60.8-15.4s-43-16.6-67.2-16.6m0 36c-24.2 0-56.26 8.3-83.09 16.4c-10.02 3-19.26 6-26.91 8.7v19c8.36-3 19.57-6.7 32.11-10.5C76.28 468.7 108.2 461 128 461s39.8 7.4 60.8 15.4s43 16.6 67.2 16.6s46.2-8.6 67.2-16.6s41-15.4 60.8-15.4s51.7 7.7 77.9 15.6c12.5 3.8 23.7 7.5 32.1 10.5v-19c-7.7-2.6-16.9-5.7-26.9-8.7c-26.8-8.1-58.9-16.4-83.1-16.4s-46.2 8.6-67.2 16.6s-41 15.4-60.8 15.4s-39.8-7.4-60.8-15.4s-43-16.6-67.2-16.6" },
  road: { box: [640, 512], d: "M64 32C28.7 32 0 60.7 0 96v304c0 44.2 35.8 80 80 80c26.2 0 49.4-12.6 64-32c14.6 19.4 37.8 32 64 32c44.2 0 80-35.8 80-80c0-5.5-.6-10.8-1.6-16h163.2c-1 5.2-1.6 10.5-1.6 16c0 44.2 35.8 80 80 80s80-35.8 80-80c0-5.5-.6-10.8-1.6-16h1.6c17.7 0 32-14.3 32-32v-90.3c0-9.2-3.2-18.2-9-25.3l-58.8-71.8c-10.6-13-26.5-20.5-43.3-20.5L480 144V96c0-35.3-28.7-64-64-64zm521 224H480v-64h48.8c2.4 0 4.7 1.1 6.2 2.9zm-57 112a32 32 0 1 1 0 64a32 32 0 1 1 0-64m-352 32a32 32 0 1 1 64 0a32 32 0 1 1-64 0m-96-32a32 32 0 1 1 0 64a32 32 0 1 1 0-64" },
};
const MODE_ICON = Object.fromEntries(Object.entries(MODE_SHAPE).map(([m, { box: [w, h], d }]) => [m, sprite((x) => {
  const k = 92 / Math.max(w, h);  // fit the shape's own box into the 96px sprite, centred
  x.translate(48 - w * k / 2, 48 - h * k / 2); x.scale(k, k); x.fillStyle = "#fff"; x.fill(new Path2D(d));
})]));
document.querySelector(".legend")?.insertAdjacentHTML("beforeend", Object.entries(MODE_SHAPE).map(([m, { box: [w, h], d }]) =>
  `<span><svg viewBox="0 0 ${w} ${h}" width="15" height="13" fill="${SHIP}" style="vertical-align:-2px;margin-right:5px"><path d="${d}"/></svg>By ${m}</span>`).join(""));
// a Shipment is a small cream badge with a fine ink ring; its mode glyph sits on top, tinted by risk
const badgeTex = sprite((x) => {
  x.shadowColor = "rgba(31,42,36,.22)"; x.shadowBlur = 8; x.shadowOffsetY = 2;
  x.fillStyle = "#fdfbf6"; x.beginPath(); x.arc(48, 48, 34, 0, Math.PI * 2); x.fill();
  x.shadowColor = "transparent"; x.strokeStyle = "rgba(31,42,36,.28)"; x.lineWidth = 3; x.stroke();
});
const ringTex = sprite((x) => { x.strokeStyle = "#fff"; x.lineWidth = 6; x.beginPath(); x.arc(48, 48, 40, 0, Math.PI * 2); x.stroke(); });

function points(list, size, map = disc, extra = {}) {
  const geo = new THREE.BufferGeometry()
    .setAttribute("position", new THREE.Float32BufferAttribute(list.flatMap((p) => p.pos.toArray()), 3))
    .setAttribute("color", new THREE.Float32BufferAttribute(list.flatMap((p) => new THREE.Color(p.color).toArray()), 3));
  return new THREE.Points(geo, new THREE.PointsMaterial({ size, sizeAttenuation: false, map, vertexColors: true,
    transparent: true, depthWrite: false, alphaTest: 0.02, ...extra }));
}
const marker = (color) => new THREE.Sprite(new THREE.SpriteMaterial({ map: ringTex, color, transparent: true, depthTest: false, depthWrite: false }));

// Where to write a country or continent name on the globe: geography, not Customer data. A label sits on the
// country's middle, nudged off where a supplier label would usually sit. ISO 3166 alpha-2 -> [name, lat, lon, continent]
const COUNTRY = {
  DE: ["Germany", 51.0, 10.4, "EU"], PL: ["Poland", 52.2, 19.4, "EU"], CZ: ["Czechia", 49.8, 15.5, "EU"], FR: ["France", 46.6, 2.4, "EU"],
  IT: ["Italy", 42.8, 12.6, "EU"], ES: ["Spain", 40.2, -3.6, "EU"], PT: ["Portugal", 39.6, -8.0, "EU"], NL: ["Netherlands", 52.2, 5.5, "EU"],
  BE: ["Belgium", 50.6, 4.6, "EU"], AT: ["Austria", 47.6, 14.1, "EU"], CH: ["Switzerland", 46.8, 8.2, "EU"], HU: ["Hungary", 47.2, 19.4, "EU"],
  RO: ["Romania", 45.9, 24.9, "EU"], SK: ["Slovakia", 48.7, 19.7, "EU"], SE: ["Sweden", 62.5, 16.5, "EU"], FI: ["Finland", 63.5, 26.0, "EU"],
  DK: ["Denmark", 56.0, 9.5, "EU"], NO: ["Norway", 61.5, 9.0, "EU"], GB: ["United Kingdom", 53.5, -2.0, "EU"], IE: ["Ireland", 53.2, -8.0, "EU"],
  TR: ["Türkiye", 39.0, 35.2, "AS"], UA: ["Ukraine", 49.0, 31.4, "EU"], RS: ["Serbia", 44.0, 20.8, "EU"], SI: ["Slovenia", 46.1, 14.8, "EU"],
  CN: ["China", 33.5, 104.0, "AS"], KR: ["South Korea", 35.6, 128.6, "AS"], JP: ["Japan", 36.5, 138.5, "AS"], TW: ["Taiwan", 23.7, 121.0, "AS"],
  IN: ["India", 22.5, 79.0, "AS"], VN: ["Vietnam", 15.5, 106.5, "AS"], TH: ["Thailand", 15.2, 101.0, "AS"], MY: ["Malaysia", 4.0, 102.0, "AS"],
  ID: ["Indonesia", -2.5, 117.0, "AS"], PH: ["Philippines", 12.5, 122.5, "AS"], SG: ["Singapore", 1.35, 103.8, "AS"], IL: ["Israel", 31.0, 34.9, "AS"],
  AE: ["UAE", 24.0, 54.0, "AS"], SA: ["Saudi Arabia", 24.0, 45.0, "AS"], PK: ["Pakistan", 30.0, 69.5, "AS"], BD: ["Bangladesh", 23.8, 90.3, "AS"],
  US: ["United States", 39.5, -98.5, "NA"], CA: ["Canada", 57.0, -102.0, "NA"], MX: ["Mexico", 23.6, -102.5, "NA"],
  BR: ["Brazil", -10.5, -53.0, "SA"], AR: ["Argentina", -35.0, -65.0, "SA"], CL: ["Chile", -32.0, -71.0, "SA"],
  ZA: ["South Africa", -29.0, 24.5, "AF"], MA: ["Morocco", 31.8, -6.8, "AF"], EG: ["Egypt", 26.5, 30.0, "AF"], TN: ["Tunisia", 34.0, 9.5, "AF"],
  AU: ["Australia", -25.5, 134.0, "OC"], NZ: ["New Zealand", -41.5, 172.5, "OC"],
};
const CONTINENT = { EU: ["Europe", 57.5, 24.0], AS: ["Asia", 47.0, 92.0], NA: ["North America", 48.0, -102.0],
  SA: ["South America", -18.0, -58.0], AF: ["Africa", 6.0, 20.0], OC: ["Oceania", -24.0, 140.0] };

// where a Shipment is now: on its own lane, as far along as today sits between departure and arrival
function onLane(chain, etd, eta, today) {
  const t0 = Date.parse(etd), t1 = Date.parse(eta), now = Date.parse(today);
  if (chain.length < 2 || !(t1 > t0) || Number.isNaN(now)) return null;
  const t = Math.min(1, Math.max(0, (now - t0) / (t1 - t0)));
  const pts = chain.slice(1).flatMap((b, i) => arcPoints(chain[i], b).slice(i ? 1 : 0));
  const run = [0];
  for (let i = 1; i < pts.length; i++) run.push(run[i - 1] + pts[i].distanceTo(pts[i - 1]));
  const want = t * run[run.length - 1];
  const i = Math.max(1, run.findIndex((d) => d >= want));
  const f = (want - run[i - 1]) / ((run[i] - run[i - 1]) || 1);
  const v = pts[i - 1].clone().lerp(pts[i], f);
  const r = v.length(), phi = Math.atan2(v.z, -v.x);
  return { pos: v, lat: Math.asin(v.y / r) * 180 / Math.PI, lon: ((phi * 180 / Math.PI + 360) % 360) - 180 };
}

// great circle lifted off the surface, same profile as routeGlobe's lanes
function arcPoints(a, b, lift = 0) {
  const A = latLon(a.lat, a.lon), B = latLon(b.lat, b.lon), ang = A.angleTo(B), n = Math.max(8, Math.round(ang * 60));
  return Array.from({ length: n + 1 }, (_, i) => {
    const s = i / n;
    return A.clone().lerp(B, s).normalize().multiplyScalar(1.004 + Math.sin(Math.PI * s) * (0.02 + ang * (0.11 + lift)));
  });
}
// a lane is a thin tube: WebGL draws plain lines 1 px wide whatever you ask, too faint on a light globe
const line = (pts, color, opacity, radius = 0.0024) => new THREE.Mesh(
  new THREE.TubeGeometry(new THREE.CatmullRomCurve3(pts), Math.max(16, pts.length * 2), radius, 6, false),
  new THREE.MeshBasicMaterial({ color, transparent: true, opacity, depthWrite: false }));

// ---- globe ----------------------------------------------------------------------------------
function init() {
  g = routeGlobe(el, { spin: 0.05, tilt: 0.5, lon: 62, frame: 1.26, nodes: [], arcs: [], palette: PALETTE }); // our own markers and lanes, not the demo ones
  g.zoomOnWheel = true;
  g.keepSpinWhenZoomed = true;   // the globe keeps turning; only a focused location holds it still
  spinOnce();   // first open
  g.canvas.addEventListener("pointerdown", () => (intro = null));   // grabbing the globe ends the spin at once
  g.onFrame((dt) => {
    if (!intro) return;
    intro.t = Math.min(1, intro.t + dt / 2.6);
    const a = Math.PI * 2 * (1 - (1 - intro.t) ** 3);
    g.globe.rotation.y += a - intro.turned; intro.turned = a;
    if (intro.t >= 1) intro = null;
  });
  el.prepend(g.canvas);
  tip = document.createElement("div");
  tip.className = "tip"; tip.hidden = true; el.appendChild(tip);

  let downAt = null;
  g.canvas.addEventListener("pointerdown", (e) => (downAt = [e.clientX, e.clientY]));
  g.canvas.addEventListener("pointermove", pick);
  g.canvas.addEventListener("pointerleave", () => setHover(null));
  g.canvas.addEventListener("pointerup", (e) => {
    if (!downAt || Math.hypot(e.clientX - downAt[0], e.clientY - downAt[1]) > 4) return;
    if (hover) focus(hover.key);
  });
  // capture, so Esc backs out of a zoomed-in location before app.js considers closing the sidebar
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && focusKey && !e.target.closest("input, textarea, select")) { e.preventDefault(); unfocus(); }
  }, true);
  g.onFrame((dt, time) => {
    const pulse = 1 + 0.12 * Math.sin(time * 3.2);
    if (ring?.visible) ring.scale.setScalar(ring.userData.size * pulse);
    const grow = Math.min(2.4, (g.zoomLevel?.() ?? 1) ** 0.75);   // zoomed in, Shipments grow with the map, a bit slower
    for (const [m, base] of shipSprites) m.size = base * grow;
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
  const shown = labels.map((l) => ({ l, p: l.show ? screen(l.pos) : null })).filter((x) => {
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
  for (const l of geoLabels) {
    const p = screen(l.pos);
    l.el.style.visibility = p ? "visible" : "hidden";
    if (p) l.el.style.transform = `translate(${p.x.toFixed(1)}px, ${p.y.toFixed(1)}px) translate(-50%, -50%)`;
  }
}

const PRIORITY = { plant: 4, supplier: 3, ship: 1.5, port: 0 };
function pick(e) {
  const r = el.getBoundingClientRect(), mx = e.clientX - r.left, my = e.clientY - r.top;
  let best = null, bd = 14;
  for (const p of places) {
    const s = screen(p.pos);
    if (!s) continue;
    const d = Math.hypot(s.x - mx, s.y - my) - PRIORITY[p.kind];
    if (d < bd) { bd = d; best = p; }
  }
  setHover(best, mx, my);
}

function setHover(p, mx = 0, my = 0) {
  hover = p;
  g.hold = !!focusKey;
  g.pace = p ? 0.25 : 1;   // over a marker the globe slows down so its tooltip stays readable
  g.canvas.style.cursor = p ? "pointer" : "grab";
  tip.hidden = !p;
  if (hoverRing) hoverRing.visible = !!p && p.key !== focusKey;
  if (!focusKey) lightLanes(p?.key);
  if (!p) return;
  hoverRing.position.copy(p.pos);
  tip.innerHTML = tipHtml(p);
  const W = el.clientWidth, w = tip.offsetWidth, x = mx + 16 + w > W - 8 ? mx - w - 16 : mx + 16;
  tip.style.left = `${Math.max(8, Math.min(x, W - w - 8))}px`;
  tip.style.top = `${Math.max(8, Math.min(my + 14, el.clientHeight - tip.offsetHeight - 8))}px`;
}

// ---- facts ----------------------------------------------------------------------------------
const openCasesOf = (sid) => getCases().filter((c) => c.supplier_id === sid && c.state !== "closed");
const inbound = (sid) => (data?.shipments || []).filter((s) => !s.arrived && (sid == null || s.supplier_id === sid))
  .sort((a, b) => String(a.eta || "9").localeCompare(String(b.eta || "9")));
const supplierName = (id) => data?.suppliers.find((s) => s.supplier_id === id)?.name || id || "Unknown supplier";
const place = (key) => byKey.get(key);
const worst = (list) => ["high", "medium", "low"].find((r) => list.includes(r)) || "none";
const routeText = (s) => [s.origin, ...(s.via || []), s.destination].filter(Boolean).join(" → ");

function etaLine(s, label = "ETA ") {
  const d = daysTo(s.eta);
  const late = s.eta_prev && s.eta_prev !== s.eta;
  return `${label}${fmtDate(s.eta)}${d != null ? ` <span class="muted">${d < 0 ? `${-d} d ago` : d === 0 ? "today" : `in ${d} d`}</span>` : ""}${late ? ` <span class="muted">· was ${fmtDate(s.eta_prev)}</span>` : ""}`;
}

function tipHtml(p) {
  const d = p.data;
  if (p.kind === "supplier") {
    const stop = openCasesOf(d.supplier_id).filter((c) => c.line_stopper).length, ins = inbound(d.supplier_id);
    return `<div class="tt"><b>${esc(d.name)}</b><span class="rk risk-${chipLevel(d)}">${chip(d)}</span></div>
      <div class="muted">${esc([d.city, d.country].filter(Boolean).join(", "))}${d.profile?.category ? ` · ${esc(d.profile.category)}` : ""}</div>
      <div>${d.open_cases ? `${plural(d.open_cases, "open case")}${stop ? ` · <span class="risk-high">${stop} Line Stopper${stop === 1 ? "" : "s"}</span>` : ""}` : "No open cases"}</div>
      <div class="muted">${ins.length ? `${plural(ins.length, "shipment")} on the way · next ETA ${fmtDate(ins[0].eta)}` : "Nothing on the way"}</div>
      <div class="hint">Click to zoom in</div>`;
  }
  if (p.kind === "plant") {
    const stoppers = parts.filter((x) => x.line_stoppers.length).length, soon = parts.filter((x) => x.run_out_day && daysTo(x.run_out_day) < 14).length, ins = inbound();
    return `<div class="tt"><b>${esc(d.name)}</b><span class="muted">${esc(d.city || "")}</span></div>
      <div class="${stoppers ? "risk-high" : "muted"}">${plural(stoppers, "Line Stopper")}</div>
      <div class="muted">${plural(soon, "Part")} run out within 14 days</div>
      <div class="muted">${plural(ins.length, "shipment")} inbound${ins[0] ? ` · next ETA ${fmtDate(ins[0].eta)}` : ""}</div>
      <div class="hint">Click to zoom in</div>`;
  }
  if (p.kind === "port") {
    const n = (data.shipments || []).filter((s) => !s.arrived && [s.origin, s.destination, ...(s.via || [])].includes(d.code)).length;
    return `<div class="tt"><b>${esc(d.name)}</b><span class="muted">${esc(d.code)} · ${esc(d.mode || "")}</span></div>
      <div class="muted">${n ? `${plural(n, "shipment")} route${n === 1 ? "s" : ""} through here` : "No shipment routed here"}</div>
      <div class="hint">Click to zoom in</div>`;
  }
  return `<div class="tt"><b>${esc(d.reference || d.shipment_id)}</b><span class="muted">${esc(words(d.status))}</span></div>
    <div>${esc(supplierName(d.supplier_id))}</div>
    <div class="muted">${esc([d.carrier, d.mode].filter(Boolean).join(" · "))}</div>
    <div class="muted">${esc(routeText(d))}</div><div class="muted">${etaLine(d)}</div>
    <div class="hint">Click to zoom in</div>`;
}

// ---- focus ----------------------------------------------------------------------------------
function focus(key, fly = true) {
  const p = place(key);
  if (!p) return unfocus();
  focusKey = key;
  g.hold = true;
  if (fly) g.flyTo(p.lat, p.lon, ZOOM[p.kind]);
  ring.visible = true; ring.position.copy(p.pos); ring.userData.size = p.kind === "plant" ? 0.075 : 0.055;
  ring.material.color.set(p.kind === "supplier" && p.data.open_cases ? RISK[p.data.risk] : ACCENT);
  hoverRing.visible = false;
  applyFocus();
  dossier.hidden = false;
  dossier.innerHTML = dossierHtml(p);
  dossier.scrollTop = 0;
  document.body.classList.add("zoomed");
  document.querySelectorAll(".place").forEach((b) => b.classList.toggle("on", b.dataset.fly === key));
  dossier.querySelector("[data-close]")?.focus({ preventScroll: true });
}

function unfocus() {
  focusKey = null;
  g.hold = false;
  g.flyHome();
  ring.visible = false;
  applyFocus();
  dossier.hidden = true;
  document.body.classList.remove("zoomed");
  document.querySelectorAll(".place.on").forEach((b) => b.classList.remove("on"));
}

// the lanes of the hovered or focused location come forward in full colour, the rest step back
function lightLanes(key) {
  for (const l of legs) {
    const on = key && l.keys.has(key);
    l.obj.material.opacity = !key ? l.base : on ? 0.95 : 0.07;
    l.obj.material.color.set(on ? l.hot : l.color);
    l.obj.renderOrder = on ? 1 : 0;
  }
}

// lanes and labels that do not belong to the focused location step back
function applyFocus() {
  const rel = focusKey ? related.get(focusKey) || new Set() : null;
  lightLanes(focusKey || hover?.key);

  for (const l of labels) l.show = focusKey ? l.key === focusKey || rel.has(l.key) || l.kind === "plant" : l.kind !== "port";
  document.querySelector(".legend")?.classList.toggle("dim", !!focusKey);
}

// ---- panel ----------------------------------------------------------------------------------
const row = (l, val) => val ? `<div class="kv"><span>${esc(l)}</span><span>${val}</span></div>` : "";
const sec = (title, body, aside = "") => body ? `<section class="dsec"><h3>${esc(title)}${aside ? `<span class="muted">${aside}</span>` : ""}</h3>${body}</section>` : "";

function shipRows(list) {
  return list.slice(0, 8).map((s) => `<button class="drow" data-fly="h:${esc(s.shipment_id || s.reference)}">
    <span class="a">${esc(s.reference || s.shipment_id)}<small>${esc(words(s.status))}${s.mode ? ` · ${esc(s.mode)}` : ""}</small></span>
    <span class="b">${etaLine(s)}</span></button>`).join("") + (list.length > 8 ? `<div class="more">and ${list.length - 8} more</div>` : "");
}

function caseRows(list) {
  return list.map((c) => `<button class="drow" data-case="${esc(c.case_id)}">
    <span class="a">${esc(c.part_name || c.part_id || "–")}<small>${esc(TRIGGER[c.trigger_type] || words(c.trigger_type))}${c.order_number ? ` · Order ${esc(c.order_number)}` : ""}</small></span>
    <span class="b ${c.line_stopper ? "risk-high" : ""}">${c.run_out_day ? `Run-out ${fmtDate(c.run_out_day)}` : "–"}</span></button>`).join("");
}

function head(title, sub, label, level) {
  return `<div class="dtop"><div class="dtitle"><h2>${esc(title)}</h2>${label ? `<span class="rk risk-${level}">${esc(label)}</span>` : ""}</div>
    <button class="icon-btn small" data-close aria-label="Close and zoom out"><svg width="14" height="14" viewBox="0 0 14 14" fill="none" aria-hidden="true"><path d="M3 3l8 8M11 3l-8 8" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"/></svg></button></div>
    <div class="dsub">${sub}</div>`;
}

function dossierHtml(p) {
  const d = p.data;
  if (p.kind === "supplier") {
    const cs = openCasesOf(d.supplier_id), pr = d.profile || {}, ins = inbound(d.supplier_id);
    return head(d.name, esc([d.city, d.country, pr.category, pr.qualification].filter(Boolean).join(" · ")), chip(d), chipLevel(d))
      + (cs.length ? `<button class="btn dbtn" data-filter="${esc(d.supplier_id)}">Show ${plural(cs.length, "case")} on the board</button>` : "")
      + sec("Open cases", caseRows(cs), String(cs.length))
      + sec("On the way", shipRows(ins), ins.length ? String(ins.length) : "")
      + sec("Supplies", (d.supplies || []).slice(0, 6).map((c) => `<div class="drow static"><span class="a">${esc(c.name)}<small>${esc(c.component_id)}${c.primary ? " · primary source" : ""}</small></span>
          <span class="b">${c.lead_time_days != null ? `${c.lead_time_days} d lead` : ""}<small>${money(c.unit_price, c.currency)}${c.moq ? ` · MOQ ${c.moq.toLocaleString("en-GB")}` : ""}</small></span></div>`).join(""))
      + sec("Contact", row("Name", esc(pr.contact)) + row("Email", esc(d.email)) + row("Phone", esc(pr.phone)) + row("Language", esc(d.language)))
      + sec("Terms", row("Currency", esc(pr.currency)) + row("Payment", esc(pr.payment_terms)) + row("Incoterm", esc(pr.incoterm)) + row("Supplier since", esc(pr.since ? pr.since.slice(0, 4) : "")))
      + (pr.notes ? sec("Notes", `<p class="dnote">${esc(pr.notes)}</p>`) : "")
      + `<div class="dsrc">${srcLink(d.coord_src)}</div>`;
  }
  if (p.kind === "plant") {
    const stop = parts.filter((x) => x.line_stoppers.length), soon = parts.filter((x) => x.run_out_day && daysTo(x.run_out_day) < 14 && !x.line_stoppers.length);
    const ins = inbound(), sups = (data.suppliers || []).filter((s) => s.lat != null);
    return head(d.name, esc([d.city, "Plant"].filter(Boolean).join(" · ")), stop.length ? plural(stop.length, "Line Stopper") : soon.length ? "Parts running low" : "", stop.length ? "high" : "medium")
      + `<div class="stats"><div><b class="${stop.length ? "risk-high" : ""}">${stop.length}</b><span>Line Stoppers</span></div>
         <div><b class="${soon.length ? "risk-medium" : ""}">${soon.length}</b><span>Under 14 days</span></div><div><b>${ins.length}</b><span>Inbound</span></div></div>`
      + sec("Parts closest to running out", parts.filter((x) => x.run_out_day).slice(0, 5).map((x) => {
          const dd = daysTo(x.run_out_day), r = runOutRisk(x.run_out_day, x.line_stoppers.length > 0);
          return `<div class="drow static"><span class="a">${esc(x.name || x.part_id)}<small>Stock ${esc(x.stock ?? "–")} · ${esc(x.daily_use ?? "–")}/day</small></span>
            <span class="b risk-${r}">${fmtDate(x.run_out_day)}<small>${dd} d</small></span></div>`; }).join(""))
      + sec("Inbound next", shipRows(ins.slice(0, 5)), ins.length ? String(ins.length) : "")
      + sec("Suppliers", sups.map((s) => `<button class="drow" data-fly="s:${esc(s.supplier_id)}"><span class="a">${esc(s.name)}<small>${esc([s.city, s.country].filter(Boolean).join(", "))}</small></span>
          <span class="b ${s.open_cases ? "risk-" + esc(s.risk) : "muted"}">${s.open_cases ? plural(s.open_cases, "case") : "–"}</span></button>`).join(""))
      + `<div class="dsrc">${srcLink(d.src)}</div>`;
  }
  if (p.kind === "port") {
    const here = (data.shipments || []).filter((s) => [s.origin, s.destination, ...(s.via || [])].includes(d.code));
    return head(d.name, esc([d.code, d.country, d.mode].filter(Boolean).join(" · ")))
      + sec("Shipments on routes through here", shipRows(here.filter((s) => !s.arrived)), here.length ? String(here.length) : "");
  }
  const carries = d.carries.map(([o, part]) => `${o}${part === "*" ? "" : ` · ${part}`}`);
  return head(d.reference || d.shipment_id, esc([words(d.status), d.mode, d.carrier].filter(Boolean).join(" · ")), d.risk === "high" || d.risk === "medium" ? RISK_TEXT[d.risk] : "", d.risk)
    + sec("Timing", row("ETA", etaLine(d, "")) + row("Departed", d.etd ? fmtDate(d.etd) : "") + row("Last report", d.updated_at ? fmtDate(d.updated_at) : ""))
    + sec("Route", `<div class="route">${esc(routeText(d))}</div>`)
    + sec("Supplier", d.supplier_id ? `<button class="drow" data-fly="s:${esc(d.supplier_id)}"><span class="a">${esc(supplierName(d.supplier_id))}</span><span class="b muted">View</span></button>` : "")
    + sec("Carries", carries.map((c) => `<div class="drow static"><span class="a">${esc(c)}</span></div>`).join(""))
    + (d.note ? sec("Note", `<p class="dnote">${esc(d.note)}</p>`) : "")
    + `<div class="dsrc">${srcLink(d.src)}</div>`;
}

dossier.addEventListener("click", (e) => {
  const t = e.target.closest("button");
  if (!t) return;
  if (t.dataset.close != null) unfocus();
  else if (t.dataset.fly) focus(t.dataset.fly);
  else if (t.dataset.case) openCase(t.dataset.case);
  else if (t.dataset.filter) { const s = place("s:" + t.dataset.filter)?.data; if (s) filterSupplier(s.supplier_id, s.name); }
});
document.getElementById("places-list").addEventListener("click", (e) => {
  const t = e.target.closest("[data-fly]");
  if (!t) return;
  setDash(false);   // the dashboard turns back into the globe, which flies to the place as it grows
  focus(t.dataset.fly);
});

// the dashboard replaces the globe: leave any zoomed-in place first and give it a spin on the way out
export function enterDash() {
  if (!g) return;
  if (focusKey) unfocus();
  setHover(null);   // no spin impulse here: a whip spin on top of the fade read as the globe shaking
  setTimeout(() => { if (document.body.classList.contains("dashing")) g.resetView?.(); }, 900);   // out of sight by then: back to the default view
}
export function leaveDash() { g?.resetView?.(); }
// one full turn, fast at first, that settles into the idle spin: on first open and whenever the logo brings you home
let intro = null;
export function spinOnce() {
  if (!matchMedia("(prefers-reduced-motion: reduce)").matches) intro = { t: 0, turned: 0 };
}
export function home() { if (focusKey) unfocus(); spinOnce(); }
export const isZoomed = () => !!focusKey || !!g?.isZoomed?.();
document.getElementById("place-search").addEventListener("input", () => renderPlaces());

// ---- draw -----------------------------------------------------------------------------------
function draw() {
  if (layer) {
    g.globe.remove(layer);
    layer.traverse((o) => { o.geometry?.dispose(); o.material?.dispose(); });
  }
  labels.forEach((l) => l.el.remove());
  geoLabels.forEach((l) => l.el.remove()); geoLabels = [];
  layer = new THREE.Group(); places = []; byKey = new Map(); legs = []; labels = []; related = new Map(); shipSprites = [];
  g.globe.add(layer);
  ring = marker(ACCENT); ring.visible = false; ring.scale.setScalar(0.06); ring.renderOrder = 5;
  hoverRing = marker(INK); hoverRing.visible = false; hoverRing.scale.setScalar(0.045); hoverRing.material.opacity = 0.7; hoverRing.renderOrder = 5;
  layer.add(ring, hoverRing);

  const add = (kind, id, lat, lon, color, d, alt = 1.006) => {
    const p = { key: `${kind[0]}:${id}`, kind, lat, lon, color, data: d, pos: latLon(lat, lon, alt) };
    places.push(p); byKey.set(p.key, p); return p;
  };
  const plant = data.plant, sups = data.suppliers.filter((s) => s.lat != null && s.lon != null);
  const empty = document.getElementById("plant-empty");
  empty.hidden = !!(plant || sups.length);
  empty.innerHTML = data.hint ? `<b>No data yet</b><span>${esc(data.hint)}</span>`
    : `<b>No coordinates found</b><span>No CSV under the data root has lat and lon for the plant or a Supplier.</span>`;

  const pp = plant && add("plant", "plant", plant.lat, plant.lon, ACCENT, plant, 1.007);
  // the countries we buy from (and the plant's), and the continents they sit on
  const codes = new Set([...sups.map((x) => x.country), plant?.country].filter((c) => c && COUNTRY[c]));
  const geo = (text, lat, lon, kind) => {
    const e = document.createElement("div"); e.className = `geo ${kind}`; e.textContent = text; e.setAttribute("aria-hidden", "true");
    el.appendChild(e); geoLabels.push({ el: e, pos: latLon(lat, lon, 1.004) });
  };
  for (const c of new Set([...codes].map((c) => COUNTRY[c][3]))) geo(...CONTINENT[c], "continent");
  for (const c of codes) geo(COUNTRY[c][0], COUNTRY[c][1], COUNTRY[c][2], "country");
  const sp = Object.fromEntries(sups.map((s) => [s.supplier_id, add("supplier", s.supplier_id, s.lat, s.lon, RISK[s.open_cases ? s.risk : "none"], s)]));
  const ports = Object.fromEntries((data.ports || []).map((x) => [x.code, add("port", x.code, x.lat, x.lon, PORT, x, 1.004)]));
  const chainOf = (s) => {
    const c = [sp[s.supplier_id], ports[s.origin], ...(s.via || []).map((code) => ports[code]), ports[s.destination], pp].filter(Boolean)
      .filter((p, i, a) => i === 0 || (p.lat !== a[i - 1].lat || p.lon !== a[i - 1].lon));
    if (c.length < 2 && sp[s.supplier_id] && pp) c.push(pp);
    return c;
  };
  const ships = data.shipments.filter((s) => !s.arrived).map((s) => {
    const chain = chainOf(s), from = chain.indexOf(ports[s.origin]);
    const at = onLane(from >= 0 ? chain.slice(from) : chain, s.etd, s.eta, data.today);
    const lat = at?.lat ?? s.last_lat, lon = at?.lon ?? s.last_lon;
    if (lat == null || lon == null) return null;
    const p = add("ship", s.shipment_id || s.reference, lat, lon, s.risk === "high" || s.risk === "medium" ? RISK[s.risk] : SHIP, s, 1.01);
    if (at) p.pos = at.pos;   // exactly on the drawn lane, at its height
    return p;
  }).filter(Boolean);

  // lanes: Supplier -> origin port -> via -> destination port -> plant, one line per leg however many shipments share it
  const legMap = new Map();
  const link = (a, b) => { related.get(a)?.add(b) ?? related.set(a, new Set([b])); related.get(b)?.add(a) ?? related.set(b, new Set([a])); };
  for (const s of data.shipments) {
    const chain = chainOf(s);
    const sh = byKey.get("h:" + (s.shipment_id || s.reference));
    const keys = [...chain.map((p) => p.key), ...(sh ? [sh.key] : [])];
    keys.forEach((k) => keys.forEach((k2) => k !== k2 && link(k, k2)));
    for (let i = 1; i < chain.length; i++) {
      const [a, b] = [chain[i - 1], chain[i]], id = [a.key, b.key].sort().join("|");
      const leg = legMap.get(id) ?? { a, b, keys: new Set(), risks: [], arrived: true };
      keys.forEach((k) => leg.keys.add(k)); leg.risks.push(s.risk); leg.arrived &&= !!s.arrived;
      legMap.set(id, leg);
    }
  }
  for (const leg of legMap.values()) {
    const risk = worst(leg.risks), base = leg.arrived ? 0.16 : risk === "none" || risk === "low" ? 0.42 : 0.7;
    const color = risk === "none" || risk === "low" ? SHIP : RISK[risk];
    const obj = line(arcPoints(leg.a, leg.b), color, base);
    layer.add(obj); legs.push({ obj, keys: leg.keys, base, color, hot: risk === "high" || risk === "medium" ? RISK[risk] : ACCENT });
  }

  layer.add(points(Object.values(ports).map((p) => ({ pos: p.pos, color: p.color })), 6));
  const badges = points(ships.map((p) => ({ pos: p.pos, color: "#ffffff" })), 32, badgeTex);
  badges.renderOrder = 2; layer.add(badges); shipSprites.push([badges.material, 32]);
  for (const mode of new Set(ships.map((p) => p.data.mode))) {  // plane, ship or truck per Shipment
    const glyphs = points(ships.filter((p) => p.data.mode === mode).map((p) => ({ pos: p.pos, color: p.color })),
      MODE_ICON[mode] ? 17 : 8, MODE_ICON[mode] ?? disc);
    glyphs.renderOrder = 3; layer.add(glyphs); shipSprites.push([glyphs.material, MODE_ICON[mode] ? 17 : 8]);
  }
  layer.add(points(Object.values(sp).map((p) => ({ pos: p.pos, color: p.color })), 11));
  if (pp) {
    layer.add(points([{ pos: pp.pos, color: ACCENT }], 26, glow));   // normal blend: added light would vanish on cream
    layer.add(points([{ pos: pp.pos, color: INK }], 7));
  }

  const addLabel = (p, html, cls) => {
    const d = document.createElement("button");
    d.className = "glabel " + cls; d.innerHTML = html;
    d.addEventListener("click", () => focus(p.key));
    el.appendChild(d);
    labels.push({ el: d, pos: p.pos, key: p.key, kind: p.kind, show: true });
  };
  Object.values(sp).forEach((p) => addLabel(p, `${esc(p.data.name)}${p.data.open_cases ? `<span class="n risk-${esc(p.data.risk)}">${p.data.open_cases}</span>` : ""}`, "sup"));
  if (pp) addLabel(pp, esc(plant.name), "hq");
  Object.values(ports).forEach((p) => addLabel(p, esc(p.data.name), "port")); // placed only while a related location is in focus

  const moving = data.shipments.filter((s) => !s.arrived).length;
  const stoppers = parts.reduce((n, p) => n + p.line_stoppers.length, 0);
  const head = document.getElementById("globe-head");
  head.innerHTML = `<span><b>${moving}</b> on the way</span><span class="${stoppers ? "risk-high" : ""}"><b>${stoppers}</b> Line Stoppers</span>
    <span><b>${data.suppliers.length}</b> Suppliers${sups.length < data.suppliers.length ? ` <span class="muted">(${sups.length} on the map)</span>` : ""}</span>`;
  renderPlaces();
  renderParts({ parts, hint: data.partsHint });
  if (focusKey && byKey.has(focusKey)) focus(focusKey, false); else if (focusKey) unfocus(); else applyFocus();
}

function renderPlaces() {
  const q = document.getElementById("place-search").value.trim().toLowerCase();
  const order = { high: 0, medium: 1, low: 2, none: 3 };
  const lvl = (d) => d.open_cases ? (d.risk === "none" ? "low" : d.risk) : "none";
  const match = (d) => !q || [d.name, d.city, d.country, d.supplier_id].some((x) => String(x || "").toLowerCase().includes(q));
  const pp = places.find((p) => p.kind === "plant");
  const sups = places.filter((p) => p.kind === "supplier" && match(p.data))
    .sort((a, b) => order[lvl(a.data)] - order[lvl(b.data)] || a.data.name.localeCompare(b.data.name));
  const item = (p, name, sub, dot, right) => `<button class="place ${p.key === focusKey ? "on" : ""}" data-fly="${esc(p.key)}"><i class="dot ${dot}"></i>
    <span class="a">${esc(name)}<small>${esc(sub)}</small></span><span class="b">${right}</span></button>`;
  const list = (pp && match(pp.data) ? item(pp, pp.data.name, [pp.data.city, "Plant"].filter(Boolean).join(" · "), "accent", "") : "")
    + sups.map((p) => item(p, p.data.name, [p.data.city, p.data.country].filter(Boolean).join(", "), lvl(p.data),
        p.data.open_cases ? `<span class="risk-${esc(lvl(p.data))}">${plural(p.data.open_cases, "case")}</span>` : "")).join("");
  document.getElementById("places-list").innerHTML = list
    || `<div class="note">${q ? "Nothing matches that search." : "No locations with coordinates yet."}</div>`;
}

function renderParts({ parts: list, hint }) {
  const box = document.getElementById("stock");
  if (!list.length) { box.innerHTML = `<div class="note">${esc(hint || "No Parts yet.")}</div>`; return; }
  const days = list.map((p) => daysTo(p.run_out_day)).filter((d) => d != null);
  const max = Math.min(60, Math.max(14, ...days));
  const pct = (x) => `${Math.max(2, Math.min(100, (x / max) * 100))}%`;
  box.innerHTML = (hint ? `<div class="note">${esc(hint)}</div>` : "") + list.map((p) => {
    const d = daysTo(p.run_out_day), stop = p.line_stoppers.length > 0, risk = runOutRisk(p.run_out_day, stop);
    const why = p.line_stoppers.map((s) => `Order ${s.order_number} expected ${s.expected_arrival}`).join("; ");
    return `<div class="bar" title="${esc(p.part_id)} · Stock ${esc(p.stock ?? "–")} · use ${esc(p.daily_use ?? "–")}/day${why ? ` · ${esc(why)}` : ""}${p.note ? ` · ${esc(p.note)}` : ""}">
      <div class="t"><span class="name">${esc(p.name || p.part_id)}</span>
        <span class="num">${p.run_out_day ? `<b class="risk-${risk}">${fmtDate(p.run_out_day)}</b> <span class="muted">${d} d</span>` : `<span class="muted">${p.note ? "see note" : "covered"}</span>`}${stop ? `<span class="stop">Line Stopper</span>` : ""}${p.open_cases ? `<span class="cases">${p.open_cases}</span>` : ""}</span></div>
      <div class="track">${d != null ? `<div class="fill ${risk}" style="width:${pct(d)}"></div>` : ""}</div>
    </div>`;
  }).join("");
}

let noGlobe = null;  // why the globe cannot draw in this browser; then the sidebar is the app

function globeUnavailable(why) {
  noGlobe = why;
  const empty = document.getElementById("plant-empty");
  empty.hidden = false;
  empty.innerHTML = `<b>This window cannot draw the globe</b>` +
    `<span>It has no graphics acceleration: it is a test browser, or Chrome's hardware acceleration is off ` +
    `(Settings, System). Open <a href="${location.href}" target="_blank" rel="noopener">${esc(location.host)}</a> ` +
    `in your everyday Chrome. Cases and data work here from the sidebar.</span>` +
    `<button type="button" class="btn" id="globe-retry">Try again</button>`;
  empty.querySelector("#globe-retry").addEventListener("click", () => {
    noGlobe = null; empty.hidden = true; show();
  });
  console.info(`globe: ${why}`);
  showTab("cases");
}

export async function show() {
  if (noGlobe) return;
  if (!g) {
    try { init(); } catch (e) { globeUnavailable(e.message); return; }
  }
  try {
    const [p, pt] = await Promise.all([api("/api/plant"), api("/api/parts")]);
    data = p; parts = pt.parts || []; data.partsHint = pt.hint;
    draw();
  } catch (e) {
    const empty = document.getElementById("plant-empty");
    empty.hidden = false;
    empty.innerHTML = `<b>Could not load the globe</b><span>${esc(e.message)}</span>`;
  }
}
