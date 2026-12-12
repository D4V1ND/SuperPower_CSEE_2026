// 3D plant view: a tilted dark world map, the Hamburg plant, suppliers, and shipments on great-circle arcs.
import * as THREE from "three";
import { OrbitControls } from "three/addons/controls/OrbitControls.js";
import { CSS2DRenderer, CSS2DObject } from "three/addons/renderers/CSS2DRenderer.js";
import { feature } from "topojson-client";
import { api, filterSupplier } from "./app.js";

const S = 0.1; // world units per degree
const COL = { ok: 0x3fb68b, warn: 0xe5a442, bad: 0xef5b5b, accent: 0x7c8cff, land: 0x3a3e4a, grid: 0x1b1e26 };
const riskColor = (r) => ({ high: COL.bad, medium: COL.warn, low: COL.accent })[r] ?? COL.ok;
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => `&#${c.charCodeAt(0)};`);
const xy = (lat, lon, z = 0) => new THREE.Vector3(lon * S, lat * S, z);

let scene, camera, renderer, labels, controls, dynamic, movers = [], hoverables = [];
const el = document.getElementById("globe");

function init() {
  scene = new THREE.Scene();
  camera = new THREE.PerspectiveCamera(38, 1, 0.1, 500);
  camera.up.set(0, 0, 1); // map lies in the XY plane; must be set before OrbitControls reads it
  renderer = new THREE.WebGLRenderer({ antialias: true, alpha: true });
  renderer.setPixelRatio(devicePixelRatio);
  el.appendChild(renderer.domElement);
  labels = new CSS2DRenderer();
  Object.assign(labels.domElement.style, { position: "absolute", inset: "0", pointerEvents: "none" });
  el.appendChild(labels.domElement);

  controls = new OrbitControls(camera, renderer.domElement);
  controls.enableDamping = true;
  controls.minDistance = 8; controls.maxDistance = 60;
  controls.maxPolarAngle = Math.PI * 0.48;
  // look at Eurasia from the south, tilted, so Hamburg and Asia both sit in frame
  controls.target.set(60 * S, 36 * S, 0);
  camera.position.set(60 * S, 36 * S - 21, 17);

  // graticule
  const g = [];
  for (let lon = -180; lon <= 180; lon += 20) g.push(xy(-60, lon), xy(80, lon));
  for (let lat = -60; lat <= 80; lat += 20) g.push(xy(lat, -180), xy(lat, 180));
  scene.add(new THREE.LineSegments(new THREE.BufferGeometry().setFromPoints(g), new THREE.LineBasicMaterial({ color: COL.grid })));

  // coastlines (geography only, no business data)
  fetch("https://cdn.jsdelivr.net/npm/world-atlas@2/land-110m.json").then((r) => r.json()).then((topo) => {
    const pts = [];
    for (const f of feature(topo, topo.objects.land).features) {
      const polys = f.geometry.type === "Polygon" ? [f.geometry.coordinates] : f.geometry.coordinates;
      for (const poly of polys) for (const ring of poly)
        for (let i = 1; i < ring.length; i++) {
          if (Math.abs(ring[i][0] - ring[i - 1][0]) > 180) continue;
          pts.push(xy(ring[i - 1][1], ring[i - 1][0]), xy(ring[i][1], ring[i][0]));
        }
    }
    scene.add(new THREE.LineSegments(new THREE.BufferGeometry().setFromPoints(pts), new THREE.LineBasicMaterial({ color: COL.land })));
  }).catch(() => {});

  new ResizeObserver(resize).observe(el);
  setupHover();
  animate();
}

function resize() {
  const w = el.clientWidth, h = el.clientHeight;
  if (!w || !h) return;
  camera.aspect = w / h; camera.updateProjectionMatrix();
  renderer.setSize(w, h); labels.setSize(w, h);
}

// great circle between two lat/lon points, lifted into an arc above the map
function arc(a, b, lift) {
  const v = (p) => {
    const la = THREE.MathUtils.degToRad(p.lat), lo = THREE.MathUtils.degToRad(p.lon);
    return new THREE.Vector3(Math.cos(la) * Math.cos(lo), Math.cos(la) * Math.sin(lo), Math.sin(la));
  };
  const va = v(a), vb = v(b), ang = va.angleTo(vb), n = 64, pts = [];
  let prevLon = a.lon;
  for (let i = 0; i <= n; i++) {
    const t = i / n;
    const p = ang < 1e-6 ? va.clone() : va.clone().multiplyScalar(Math.sin((1 - t) * ang) / Math.sin(ang))
      .add(vb.clone().multiplyScalar(Math.sin(t * ang) / Math.sin(ang)));
    let lon = THREE.MathUtils.radToDeg(Math.atan2(p.y, p.x));
    while (lon - prevLon > 180) lon -= 360;
    while (lon - prevLon < -180) lon += 360;
    prevLon = lon;
    const lat = THREE.MathUtils.radToDeg(Math.asin(THREE.MathUtils.clamp(p.z, -1, 1)));
    pts.push(xy(lat, lon, Math.sin(Math.PI * t) * lift * Math.max(0.3, ang * 1.6)));
  }
  return new THREE.CatmullRomCurve3(pts);
}

function label(html, pos, cls, onClick) {
  const d = document.createElement("div");
  d.className = "label " + (cls || "");
  d.innerHTML = html;
  if (onClick) d.addEventListener("click", onClick);
  const o = new CSS2DObject(d);
  o.position.copy(pos);
  return o;
}

function dot(pos, color, r) {
  const m = new THREE.Mesh(new THREE.SphereGeometry(r, 16, 12), new THREE.MeshBasicMaterial({ color }));
  m.position.copy(pos);
  return m;
}

function draw(data) {
  if (dynamic) { scene.remove(dynamic); dynamic.traverse((o) => o.element?.remove()); }
  dynamic = new THREE.Group(); movers = []; hoverables = [];
  scene.add(dynamic);
  const empty = document.getElementById("plant-empty");
  empty.hidden = !!(data.plant || data.suppliers.length);
  empty.textContent = "No plant or supplier data in the store yet. Press Sync.";

  const plant = data.plant;
  if (plant) {
    const p = xy(plant.lat, plant.lon);
    dynamic.add(dot(p, COL.accent, 0.22));
    const ring = new THREE.Mesh(new THREE.RingGeometry(0.35, 0.42, 48), new THREE.MeshBasicMaterial({ color: COL.accent, transparent: true, side: THREE.DoubleSide }));
    ring.position.copy(p); ring.userData.pulse = true; dynamic.add(ring);
    dynamic.add(label(`${esc(plant.name)}`, p, "plant-l"));
  }

  const supById = Object.fromEntries(data.suppliers.map((s) => [s.supplier_id, s]));
  for (const s of data.suppliers) {
    if (s.lat == null || s.lon == null) continue;
    const p = xy(s.lat, s.lon);
    const m = dot(p, riskColor(s.risk), 0.14);
    m.userData.tip = `<b>${esc(s.name)}</b><br>${esc(s.city || "")} ${esc(s.country)}<br>${s.open_cases} open case(s) · click to filter`;
    hoverables.push(m); dynamic.add(m);
    if (plant) dynamic.add(new THREE.Line(new THREE.BufferGeometry().setFromPoints(arc(s, plant, 0.5).getPoints(64)),
      new THREE.LineBasicMaterial({ color: 0x2a2d38, transparent: true, opacity: 0.6 })));
    dynamic.add(label(`${esc(s.name)}${s.open_cases ? `<span class="n">${s.open_cases}</span>` : ""}`, p, "",
      () => filterSupplier(s.supplier_id, s.name)));
  }

  for (const sh of data.shipments) {
    const sup = supById[sh.supplier_id];
    const from = sh.origin_port || (sup?.lat != null ? sup : null);
    const to = sh.destination_port || plant;
    if (!from || !to || from.lat == null || to.lat == null) continue;
    const color = riskColor(sh.risk);
    const curve = arc(from, to, sh.mode === "air" ? 1.4 : 1);
    dynamic.add(new THREE.Line(new THREE.BufferGeometry().setFromPoints(curve.getPoints(96)),
      new THREE.LineBasicMaterial({ color, transparent: true, opacity: 0.35 })));
    const arrived = /arriv|deliver/.test(sh.status);
    const t = arrived ? 1 : sh.status === "booked" ? 0 : sh.progress ?? 0;
    const m = dot(curve.getPoint(t), color, 0.11);
    m.userData.tip = `<b>${esc(sh.shipment_id)}</b> · ${esc(sh.mode)} · ${esc(sh.status)}<br>` +
      `${esc(from.name || from.code || "")} → ${esc(to.name || to.code || "")}<br>ETD ${esc(sh.etd || "—")} · ETA ${esc(sh.eta || "—")}` +
      `${sh.progress != null ? ` · ${Math.round(sh.progress * 100)}%` : ""}<br>${esc(sh.material_ids.join(", "))}` +
      `<br>${sh.open_cases} open case(s) on these materials`;
    hoverables.push(m); dynamic.add(m);
    if (t > 0 && !arrived) {  // a faint comet runs the travelled part of the route, ending on the real position
      const c = dot(curve.getPoint(0), color, 0.05);
      c.material = c.material.clone(); c.material.transparent = true;
      movers.push({ mesh: c, curve, end: t, phase: Math.random() });
      dynamic.add(c);
    }
  }
  renderStock(data.stock);
}

function renderStock(stock) {
  const box = document.getElementById("stock");
  if (!stock.length) { box.innerHTML = `<div class="empty" style="padding:16px 0">No stock cover in the store yet.</div>`; return; }
  const max = Math.min(60, Math.max(14, ...stock.map((s) => Math.max(s.days_of_cover ?? 0, s.safety_days ?? 0))));
  box.innerHTML = stock.map((s) => {
    const d = s.days_of_cover;
    const cls = d == null ? "" : d < 5 ? "bad" : d < 10 || (s.safety_days != null && d < s.safety_days) ? "warn" : "";
    const pct = (v) => `${Math.min(100, (v / max) * 100)}%`;
    return `<div class="bar" title="${esc(s.material_id)} · usable ${esc(s.usable_qty)} · need ${esc(s.daily_need)}/day${s.safety_qty != null ? ` · safety ${esc(s.safety_qty)}` : ""}">
      <div class="t"><span>${esc(s.description || s.material_id)}</span>
        <span class="num">${d == null ? "not planned" : d.toFixed(1) + "d"}${s.safety_days != null ? ` / ${s.safety_days.toFixed(1)}d` : ""}${s.open_cases ? ` · <span style="color:var(--bad)">${s.open_cases}</span>` : ""}</span></div>
      <div class="track">${d != null ? `<div class="fill ${cls}" style="width:${pct(d)}"></div>` : ""}
        ${s.safety_days != null ? `<div class="safe" style="left:${pct(s.safety_days)}"></div>` : ""}</div>
    </div>`;
  }).join("");
}

function setupHover() {
  const ray = new THREE.Raycaster(), mouse = new THREE.Vector2();
  const tip = document.createElement("div");
  tip.className = "tip"; tip.hidden = true; el.appendChild(tip);
  renderer.domElement.addEventListener("pointermove", (e) => {
    const r = el.getBoundingClientRect();
    mouse.set(((e.clientX - r.left) / r.width) * 2 - 1, -((e.clientY - r.top) / r.height) * 2 + 1);
    ray.setFromCamera(mouse, camera);
    ray.params.Points = { threshold: 0.2 };
    const hit = ray.intersectObjects(hoverables)[0];
    tip.hidden = !hit;
    if (hit) { tip.innerHTML = hit.object.userData.tip; tip.style.left = `${e.clientX - r.left + 14}px`; tip.style.top = `${e.clientY - r.top + 10}px`; }
  });
}

function animate(now = 0) {
  requestAnimationFrame(animate);
  const s = now / 1000;
  for (const m of movers) {
    const f = ((s * 0.25 + m.phase) % 1);
    m.mesh.position.copy(m.curve.getPoint(f * m.end));
    m.mesh.material.opacity = 0.9 * (1 - f);
  }
  dynamic?.children.forEach((o) => { if (o.userData.pulse) { const k = 1 + 0.5 * ((s * 0.6) % 1); o.scale.setScalar(k); o.material.opacity = 1.5 - k; } });
  controls.update();
  renderer.render(scene, camera);
  labels.render(scene, camera);
}

export async function show() {
  if (!scene) init();
  requestAnimationFrame(resize);
  draw(await api("/api/plant"));
}
