// Four interactive 3D globes. Each export mounts into a sized element and returns a handle:
//   { dispose, scene, globe, camera, canvas, onFrame(fn), hold }  (add markers to `globe` with latLon;
//   onFrame(fn) runs fn(dt, time) after each spin step; set hold = true to pause the idle spin).
//   import { nightEarth, wireEarth, dayEarth, routeGlobe } from './globes.js'
//   const g = routeGlobe(document.querySelector('#globe'));  ...  g.dispose();
// Needs an import map entry for "three" (see index.html).
import * as THREE from 'three';

const TEX = 'https://cdn.jsdelivr.net/gh/mrdoob/three.js@r170/examples/textures/planets/';
const loader = new THREE.TextureLoader();
const tex = (file, srgb = true) => {
  const t = loader.load(TEX + file);
  if (srgb) t.colorSpace = THREE.SRGBColorSpace;
  t.anisotropy = 8;
  return t;
};

// lat/lon (degrees) -> unit vector, matching SphereGeometry's UV layout
export function latLon(lat, lon, r = 1) {
  const phi = ((lon + 180) / 360) * Math.PI * 2, la = (lat * Math.PI) / 180;
  return new THREE.Vector3(-Math.cos(phi) * Math.cos(la), Math.sin(la), Math.sin(phi) * Math.cos(la)).multiplyScalar(r);
}
const faceLon = lon => Math.PI / 2 - ((lon + 180) / 360) * Math.PI * 2;

// world-space normal + view vector, shared by every sphere shader
const VERT = /* glsl */ `
  varying vec2 vUv; varying vec3 vN; varying vec3 vV;
  void main() {
    vec4 wp = modelMatrix * vec4(position, 1.0);
    vUv = uv; vN = normalize(mat3(modelMatrix) * normal); vV = normalize(cameraPosition - wp.xyz);
    gl_Position = projectionMatrix * viewMatrix * wp;
  }`;
const OUT = '\n#include <tonemapping_fragment>\n#include <colorspace_fragment>\n}';

const sphere = (r, uniforms, frag, extra = {}) =>
  new THREE.Mesh(new THREE.SphereGeometry(r, 128, 64), new THREE.ShaderMaterial({ uniforms, vertexShader: VERT, fragmentShader: frag + OUT, ...extra }));

// Soft halo just outside the limb: a back-faced shell, brightest where it meets the globe;
// sun (optional) concentrates it on the lit side. light: alpha-blended instead of added, for globes drawn on a light page.
function halo(color, r, power, strength, sun = new THREE.Vector3(), bias = 0, light = false) {
  const k = Math.sqrt(1 - 1 / (r * r)); // -dot(n,v) at the globe's silhouette
  return sphere(r, { c: { value: new THREE.Color(color) }, s: { value: sun } }, /* glsl */ `
    uniform vec3 c; uniform vec3 s; varying vec3 vN; varying vec3 vV;
    void main() {
      float i = pow(clamp(-dot(vN, vV) / ${k.toFixed(4)}, 0.0, 1.0), ${power.toFixed(2)}) * ${strength.toFixed(2)};
      i *= mix(1.0, smoothstep(-0.3, 0.8, dot(normalize(vN), s)), ${bias.toFixed(2)});
      gl_FragColor = ${light ? 'vec4(c, clamp(i, 0.0, 1.0))' : 'vec4(c * i, 1.0)'};`,
    { side: THREE.BackSide, blending: light ? THREE.NormalBlending : THREE.AdditiveBlending, transparent: true, depthWrite: false });
}

function softDot() {
  const c = document.createElement('canvas'); c.width = c.height = 64;
  const g = c.getContext('2d'), grd = g.createRadialGradient(32, 32, 0, 32, 32, 32);
  grd.addColorStop(0, '#fff'); grd.addColorStop(0.3, 'rgba(255,255,255,0.6)'); grd.addColorStop(1, 'rgba(255,255,255,0)');
  g.fillStyle = grd; g.fillRect(0, 0, 64, 64);
  return new THREE.CanvasTexture(c);
}

// ---------------------------------------------------------------------------------------------
// Shared stage: renderer, camera fit, drag with momentum, eased idle spin, reduced motion.
// Timing (seconds): momentum glide 0.65 time-constant, idle spin eases back in over 1.8 after a
// 0.4 hold, tilt settles to rest with a 1.4 time-constant.
// ---------------------------------------------------------------------------------------------
function stage(el, { spin, tilt = 0.3, lon = 0, frame: fitTo = 1.28 }, build) {   // frame: smaller fills more of the box
  const renderer = new THREE.WebGLRenderer({ antialias: true, alpha: true });
  renderer.setPixelRatio(Math.min(devicePixelRatio, 2));
  const canvas = renderer.domElement;
  Object.assign(canvas.style, { width: '100%', height: '100%', display: 'block', cursor: 'grab', touchAction: 'pan-y' });
  el.appendChild(canvas);

  const scene = new THREE.Scene();
  const camera = new THREE.PerspectiveCamera(30, 1, 0.1, 100);
  const globe = new THREE.Group();
  globe.rotation.set(tilt, faceLon(lon), 0);
  scene.add(globe);
  const ctx = { scene, globe, camera, renderer, time: 0 };
  const update = build(ctx) || (() => {});
  const hooks = [];
  const handle = { scene, globe, camera, canvas, hold: false, onFrame: fn => hooks.push(fn) };
  // Camera focus: flyTo eases the globe to face a point and dollies in; flyHome eases back and lets it spin again.
  // zoom 1 is the default framing. Dragging releases the facing lock but keeps the zoom.
  let dist = 4, zoom = 1, zoomTo = 1, focus = null;
  const TAU = Math.PI * 2, wrap = a => ((a + Math.PI) % TAU + TAU) % TAU - Math.PI;
  handle.flyTo = (lat, lon, z = 2) => {
    focus = { yaw: faceLon(lon), pitch: THREE.MathUtils.clamp((lat * Math.PI) / 180, -1.0, 1.0) };
    zoomTo = THREE.MathUtils.clamp(z, 1, 4);
  };
  handle.flyHome = () => { focus = null; zoomTo = 1; };
  // resetView eases back to the framing the globe started with, then lets the idle spin carry on
  handle.resetView = () => { focus = { yaw: faceLon(lon), pitch: tilt, release: true }; zoomTo = 1; vel = 0; };
  handle.isZoomed = () => zoomTo > 1.001;
  handle.zoomLevel = () => zoom;   // 1 = default framing, up to 4
  handle.kick = v => { vel += v; };   // a spin impulse in rad/s that decays on its own (about 0.65 s time-constant)

  const fit = () => {
    const w = el.clientWidth || 1, h = el.clientHeight || 1;
    renderer.setSize(w, h, false);
    camera.aspect = w / h;
    dist = fitTo / (Math.tan((15 * Math.PI) / 180) * Math.min(1, w / h));
    camera.position.set(0, 0, dist / zoom);
    camera.updateProjectionMatrix();
    ctx.px = h * renderer.getPixelRatio(); // device px of canvas height, for point sizes
  };
  const ro = new ResizeObserver(fit);
  ro.observe(el);
  fit();

  const mq = matchMedia('(prefers-reduced-motion: reduce)');
  let still = mq.matches;
  const onMq = e => (still = e.matches);
  mq.addEventListener('change', onMq);

  let dragging = false, lx = 0, ly = 0, lt = 0, vel = 0, sinceRelease = 0;
  const down = e => {
    dragging = true; vel = 0; focus = null; lx = e.clientX; ly = e.clientY; lt = e.timeStamp;
    canvas.setPointerCapture(e.pointerId); canvas.style.cursor = 'grabbing';
  };
  const move = e => {
    if (!dragging) return;
    const dx = e.clientX - lx, dy = e.clientY - ly, dt = Math.max((e.timeStamp - lt) / 1000, 1 / 240);
    const dRot = (dx / el.clientWidth) * Math.PI;
    globe.rotation.y += dRot;
    globe.rotation.x = THREE.MathUtils.clamp(globe.rotation.x + (dy / el.clientHeight) * Math.PI * 0.6, -0.9, 0.9);
    vel = vel * 0.6 + (dRot / dt) * 0.4; // smoothed release velocity, rad/s
    lx = e.clientX; ly = e.clientY; lt = e.timeStamp;
  };
  const up = e => {
    if (!dragging) return;
    dragging = false; sinceRelease = 0; canvas.style.cursor = 'grab';
    if (e.timeStamp - lt > 80) vel = 0; // held still before letting go: no fling
    vel = THREE.MathUtils.clamp(vel, -6, 6);
  };
  canvas.addEventListener('pointerdown', down);
  canvas.addEventListener('pointermove', move);
  canvas.addEventListener('pointerup', up);
  canvas.addEventListener('pointercancel', up);
  canvas.addEventListener('wheel', e => {
    if (!handle.zoomOnWheel) return;
    e.preventDefault();
    zoomTo = THREE.MathUtils.clamp(zoomTo * Math.exp(-e.deltaY * 0.0015), 1, 4);
  }, { passive: false });

  const ease = t => 0.5 - 0.5 * Math.cos(Math.PI * THREE.MathUtils.clamp(t, 0, 1)); // easeInOutSine
  let raf, last = performance.now();
  sinceRelease = -0.6; // first ease-in starts shortly after mount
  const frame = now => {
    const dt = Math.min((now - last) / 1000, 1 / 20);
    last = now;
    if (!still) ctx.time += dt;
    if (!dragging) {
      sinceRelease += dt;
      vel *= Math.exp(-dt / 0.65);
      if (focus) {
        const k = still ? 1 : 1 - Math.exp(-dt / 0.3);
        globe.rotation.y += wrap(focus.yaw - globe.rotation.y) * k;
        globe.rotation.x += (focus.pitch - globe.rotation.x) * k;
        if (focus.release && Math.abs(wrap(focus.yaw - globe.rotation.y)) < 0.004 && Math.abs(focus.pitch - globe.rotation.x) < 0.004) focus = null;
      } else {
        const zoomed = zoomTo > 1.001;
        // handle.pace (default 1) scales the idle spin; handle.keepSpinWhenZoomed lets it turn while zoomed
        const paused = still || handle.hold || (zoomed && !handle.keepSpinWhenZoomed);
        const idle = paused ? 0 : spin * (handle.pace ?? 1) * ease((sinceRelease - 0.4) / 1.8);
        globe.rotation.y += (idle + vel) * dt;
        if (!zoomed) globe.rotation.x += (tilt - globe.rotation.x) * (1 - Math.exp(-dt / 1.4));
      }
    }
    if (Math.abs(zoomTo - zoom) > 1e-4) {
      zoom += (zoomTo - zoom) * (still ? 1 : 1 - Math.exp(-dt / 0.32));
      camera.position.z = dist / zoom;
    }
    update(ctx, dt);
    for (const fn of hooks) fn(dt, ctx.time);
    renderer.render(scene, camera);
    raf = requestAnimationFrame(frame);
  };
  raf = requestAnimationFrame(frame);

  return Object.assign(handle, {
    dispose() {
      cancelAnimationFrame(raf);
      ro.disconnect();
      mq.removeEventListener('change', onMq);
      scene.traverse(o => {
        o.geometry?.dispose();
        if (o.material) for (const v of Object.values(o.material.uniforms || {})) v.value?.isTexture && v.value.dispose();
        o.material?.map?.dispose();
        o.material?.dispose();
      });
      renderer.dispose();
      canvas.remove();
    },
  });
}

// ---------------------------------------------------------------------------------------------
// 1. Night Earth: dark planet, warm city lights, thin blue limb, sun flare on the edge.
// ---------------------------------------------------------------------------------------------
export function nightEarth(el, opts = {}) {
  return stage(el, { spin: 0.026, tilt: 0.42, lon: -85, ...opts }, ({ scene, globe }) => {
    const sun = new THREE.Vector3(0.75, 0.62, -0.25).normalize();
    globe.add(sphere(1, { day: { value: tex('earth_atmos_2048.jpg') }, night: { value: tex('earth_lights_2048.png') }, sun: { value: sun } }, /* glsl */ `
      uniform sampler2D day, night; uniform vec3 sun; varying vec2 vUv; varying vec3 vN; varying vec3 vV;
      void main() {
        vec3 n = normalize(vN); float l = dot(n, sun);
        vec3 col = texture2D(day, vUv).rgb * vec3(0.012, 0.016, 0.026);                         // faint land relief
        col += texture2D(day, vUv).rgb * smoothstep(0.3, 0.75, l) * 0.35;                       // sunlit sliver
        vec3 lights = texture2D(night, vUv).rgb;
        col += lights * lights * vec3(1.0, 0.62, 0.28) * 2.4 * smoothstep(0.15, -0.2, l);       // amber city lights
        float rim = pow(1.0 - max(dot(n, normalize(vV)), 0.0), 5.0);
        col += vec3(0.2, 0.45, 1.0) * rim * (0.04 + 1.4 * smoothstep(0.05, 0.7, l));
        gl_FragColor = vec4(col, 1.0);`));
    scene.add(halo('#3d7bff', 1.035, 3.5, 0.6, sun, 0.9));

    // sun flare parked on the upper-right limb (camera space, does not spin with the globe)
    const c = document.createElement('canvas'); c.width = c.height = 128;
    const g = c.getContext('2d'), grd = g.createRadialGradient(64, 64, 0, 64, 64, 64);
    grd.addColorStop(0, 'rgba(255,255,255,1)'); grd.addColorStop(0.08, 'rgba(255,246,230,0.9)');
    grd.addColorStop(0.25, 'rgba(255,214,170,0.25)'); grd.addColorStop(1, 'rgba(255,200,150,0)');
    g.fillStyle = grd; g.fillRect(0, 0, 128, 128);
    const flare = new THREE.Sprite(new THREE.SpriteMaterial({ map: new THREE.CanvasTexture(c), blending: THREE.AdditiveBlending, depthTest: false }));
    flare.position.set(0.7, 0.73, 0.1); flare.scale.setScalar(0.55);
    scene.add(flare);
  });
}

// ---------------------------------------------------------------------------------------------
// 2. Wireframe Earth: triangulated lat/long mesh, near-black body, bright white coastlines.
// ---------------------------------------------------------------------------------------------
export function wireEarth(el, opts = {}) {
  return stage(el, { spin: 0.035, tilt: 0.38, lon: -78, ...opts }, ({ scene, globe }) => {
    globe.add(sphere(0.995, { mask: { value: tex('earth_specular_2048.jpg', false) } }, /* glsl */ `
      uniform sampler2D mask; varying vec2 vUv; varying vec3 vN; varying vec3 vV;
      float m(vec2 o) { return texture2D(mask, vUv + o).r; }
      void main() {
        vec2 d = vec2(1.2 / 2048.0, 1.2 / 1024.0);
        float edge = abs(m(vec2(d.x, 0.0)) - m(vec2(-d.x, 0.0))) + abs(m(vec2(0.0, d.y)) - m(vec2(0.0, -d.y)));
        float facing = max(dot(normalize(vN), normalize(vV)), 0.0);
        vec3 col = vec3(0.004, 0.006, 0.012) + vec3(0.03, 0.045, 0.09) * pow(1.0 - facing, 3.0);
        col += vec3(0.92, 0.95, 1.0) * smoothstep(0.25, 0.7, edge) * (0.35 + 0.65 * facing);
        gl_FragColor = vec4(col, 1.0);`));
    globe.add(new THREE.LineSegments(
      new THREE.WireframeGeometry(new THREE.SphereGeometry(1, 56, 30)),
      new THREE.LineBasicMaterial({ color: '#a9b4c6', transparent: true, opacity: 0.42 })));
    scene.add(halo('#7f9cc9', 1.03, 2.5, 0.28));
  });
}

// ---------------------------------------------------------------------------------------------
// 3. Day Earth: sunlit planet, drifting clouds, ocean glint, sky-blue atmosphere.
// ---------------------------------------------------------------------------------------------
export function dayEarth(el, opts = {}) {
  return stage(el, { spin: 0.035, tilt: 0.3, lon: 15, ...opts }, ({ scene, globe }) => {
    const sun = { value: new THREE.Vector3(0.6, 0.38, 0.7).normalize() };
    globe.add(sphere(1, { day: { value: tex('earth_atmos_2048.jpg') }, night: { value: tex('earth_lights_2048.png') }, spec: { value: tex('earth_specular_2048.jpg', false) }, sun }, /* glsl */ `
      uniform sampler2D day, night, spec; uniform vec3 sun; varying vec2 vUv; varying vec3 vN; varying vec3 vV;
      void main() {
        vec3 n = normalize(vN), v = normalize(vV); float l = dot(n, sun);
        float lit = smoothstep(-0.12, 0.4, l);
        vec3 col = texture2D(day, vUv).rgb * (0.02 + 1.0 * max(l, 0.0));
        col += vec3(1.0, 0.93, 0.8) * pow(max(dot(n, normalize(sun + v)), 0.0), 90.0) * texture2D(spec, vUv).r * 0.45;
        col += texture2D(night, vUv).rgb * vec3(1.0, 0.7, 0.4) * 0.5 * (1.0 - lit);
        col += vec3(0.35, 0.6, 1.0) * pow(1.0 - max(dot(n, v), 0.0), 3.0) * (0.15 + 0.85 * lit);
        gl_FragColor = vec4(col, 1.0);`));
    const clouds = sphere(1.008, { map: { value: tex('earth_clouds_1024.png', false) }, sun }, /* glsl */ `
      uniform sampler2D map; uniform vec3 sun; varying vec2 vUv; varying vec3 vN; varying vec3 vV;
      void main() {
        float a = texture2D(map, vUv).a;
        gl_FragColor = vec4(vec3(1.0) * (0.04 + max(dot(normalize(vN), sun), 0.0)), a * 0.9);`,
      { transparent: true, depthWrite: false });
    globe.add(clouds);
    scene.add(halo('#6fa8ff', 1.04, 3.0, 0.7, sun.value, 0.6));
    return (_, dt) => { clouds.rotation.y += dt * 0.006; };
  });
}

// ---------------------------------------------------------------------------------------------
// 4. Route Globe: dot-matrix land on a plum sphere, warm rim, arcs with travelling pulses,
//    pulsing nodes. opts.nodes = [{ lat, lon, hub? }], opts.arcs = [[fromIndex, toIndex], ...]
//    opts.palette (optional) recolours the sphere for a light page:
//    { ocean, rim, halo, land: [far, near], landAlpha }  (any colour THREE.Color accepts; omit for the dark default)
// ---------------------------------------------------------------------------------------------
const PORTS = [
  { lat: 51.9, lon: 4.5 }, { lat: 53.5, lon: 10.0 }, { lat: 25.3, lon: 55.3 }, { lat: 1.3, lon: 103.8 },
  { lat: 31.2, lon: 121.5 }, { lat: 19.1, lon: 72.9 }, { lat: 45, lon: 85, hub: true }, { lat: -33.9, lon: 18.4 },
];
const LANES = [[0, 6], [6, 3], [2, 0], [3, 4], [5, 3], [1, 2], [7, 3], [6, 4]];

export function routeGlobe(el, opts = {}) {
  const { nodes = PORTS, arcs = LANES, palette } = opts;
  const C = c => new THREE.Color(c);
  const pal = palette && { ocean: { value: C(palette.ocean) }, rim: { value: C(palette.rim) },
    land0: { value: C(palette.land[0]) }, land1: { value: C(palette.land[1]) }, landAlpha: { value: palette.landAlpha ?? 0.6 } };
  return stage(el, { spin: 0.017, tilt: 0.36, lon: 55, ...opts }, ctx => {
    const { scene, globe } = ctx;
    const warm = new THREE.Vector3(0.45, 0.6, 0.5).normalize();
    const u = { time: { value: 0 }, px: { value: 600 }, warm: { value: warm } };

    globe.add(pal ? sphere(1, { warm: u.warm, ocean: pal.ocean, rim: pal.rim }, /* glsl */ `
      uniform vec3 warm, ocean, rim; varying vec3 vN; varying vec3 vV;
      void main() {
        vec3 n = normalize(vN); float f = 1.0 - max(dot(n, normalize(vV)), 0.0);
        vec3 col = mix(ocean, rim, pow(f, 3.0) * (0.55 + 0.35 * smoothstep(-0.4, 0.7, dot(n, warm))));
        gl_FragColor = vec4(col, 1.0);`) : sphere(1, { warm: u.warm }, /* glsl */ `
      uniform vec3 warm; varying vec3 vN; varying vec3 vV;
      void main() {
        vec3 n = normalize(vN); float f = 1.0 - max(dot(n, normalize(vV)), 0.0);
        vec3 col = vec3(0.004, 0.002, 0.006) + vec3(0.008, 0.004, 0.011) * (1.0 - f);
        col += vec3(1.0, 0.42, 0.14) * pow(f, 5.0) * (0.4 + 1.2 * smoothstep(-0.4, 0.7, dot(n, warm)));
        gl_FragColor = vec4(col, 1.0);`));
    scene.add(pal ? halo(palette.halo, 1.05, 2.4, 0.55, undefined, 0, true) : halo('#ff7a2e', 1.05, 3.2, 0.4));

    // dot-matrix land, sampled from the ocean mask once it loads
    new THREE.ImageLoader().setCrossOrigin('anonymous').load(TEX + 'earth_specular_2048.jpg', img => {
      const W = 1024, H = 512, c = document.createElement('canvas');
      c.width = W; c.height = H;
      const g = c.getContext('2d', { willReadFrequently: true });
      g.drawImage(img, 0, 0, W, H);
      const px = g.getImageData(0, 0, W, H).data, pos = [];
      for (let lat = -84; lat <= 84; lat += 0.7) {
        const n = Math.round((360 / 0.7) * Math.cos((lat * Math.PI) / 180));
        for (let i = 0; i < n; i++) {
          const lon = -180 + (i / n) * 360;
          const x = Math.floor(((lon + 180) / 360) * (W - 1)), y = Math.floor(((90 - lat) / 180) * (H - 1));
          if (px[(y * W + x) * 4] < 110) pos.push(...latLon(lat, lon, 1.002).toArray());
        }
      }
      const geo = new THREE.BufferGeometry().setAttribute('position', new THREE.Float32BufferAttribute(pos, 3));
      globe.add(new THREE.Points(geo, new THREE.ShaderMaterial({
        uniforms: { ...u, ...(pal || {}) }, defines: pal ? { PALETTE: 1 } : {}, transparent: true, depthWrite: false,
        vertexShader: /* glsl */ `
          uniform float px; uniform vec3 warm; varying float vA; varying float vT;
          void main() {
            vec4 wp = modelMatrix * vec4(position, 1.0); vec3 n = normalize(wp.xyz);
            vA = smoothstep(0.0, 0.35, dot(n, normalize(cameraPosition - wp.xyz)));
            vT = smoothstep(-0.15, 0.6, dot(n, warm));
            gl_PointSize = px / 330.0; gl_Position = projectionMatrix * viewMatrix * wp;
          }`,
        fragmentShader: /* glsl */ `
          varying float vA; varying float vT;
          #ifdef PALETTE
          uniform vec3 land0, land1; uniform float landAlpha;
          #endif
          void main() {
            float d = length(gl_PointCoord - 0.5); if (d > 0.5) discard;
          #ifdef PALETTE
            gl_FragColor = vec4(mix(land0, land1, vT), vA * smoothstep(0.5, 0.2, d) * landAlpha);
          #else
            gl_FragColor = vec4(mix(vec3(0.62, 0.5, 0.92), vec3(1.0, 0.74, 0.52), vT), vA * smoothstep(0.5, 0.2, d) * 0.85);
          #endif
          ` + OUT,
      })));
    });

    // arcs: great circles lifted off the surface; a lit tail runs along each, eased in and out
    const ease = 'float e(float t){ return t < 0.5 ? 4.0*t*t*t : 1.0 - pow(-2.0*t + 2.0, 3.0) / 2.0; }';
    const SEG = 96, arcPts = [];
    arcs.forEach(([a, b], k) => {
      const A = latLon(nodes[a].lat, nodes[a].lon), B = latLon(nodes[b].lat, nodes[b].lon);
      const ang = A.angleTo(B), pos = [], t = [];
      const pts = [];
      for (let i = 0; i <= SEG; i++) {
        const s = i / SEG, p = A.clone().lerp(B, s).normalize().multiplyScalar(1.003 + Math.sin(Math.PI * s) * (0.04 + ang * 0.13));
        pos.push(...p.toArray()); t.push(s); pts.push(p);
      }
      arcPts.push(pts);
      const geo = new THREE.BufferGeometry()
        .setAttribute('position', new THREE.Float32BufferAttribute(pos, 3))
        .setAttribute('t', new THREE.Float32BufferAttribute(t, 1));
      globe.add(new THREE.Line(geo, new THREE.ShaderMaterial({
        uniforms: { ...u, phase: { value: k * 0.37 } }, transparent: true, depthWrite: false, blending: THREE.AdditiveBlending,
        vertexShader: 'attribute float t; varying float vT; void main(){ vT = t; gl_Position = projectionMatrix * modelViewMatrix * vec4(position,1.0); }',
        fragmentShader: /* glsl */ `
          uniform float time, phase; varying float vT; ${ease}
          void main() {
            float h = e(fract(time / 3.6 + phase)) * 1.3 - 0.1, d = h - vT;
            float tail = d > 0.0 ? smoothstep(0.28, 0.0, d) : 0.0;
            gl_FragColor = vec4(vec3(1.0, 0.92, 0.84) * (0.28 + 1.1 * tail), 1.0);
          ` + OUT,
      })));
    });

    // node markers: bright core, soft glow, ring that blooms outward (ease-out) and fades
    const nGeo = new THREE.BufferGeometry()
      .setAttribute('position', new THREE.Float32BufferAttribute(nodes.flatMap(n => latLon(n.lat, n.lon, 1.006).toArray()), 3))
      .setAttribute('hub', new THREE.Float32BufferAttribute(nodes.map(n => (n.hub ? 1 : 0)), 1))
      .setAttribute('seed', new THREE.Float32BufferAttribute(nodes.map((_, i) => (i * 0.618) % 1), 1));
    globe.add(new THREE.Points(nGeo, new THREE.ShaderMaterial({
      uniforms: u, transparent: true, depthWrite: false,
      vertexShader: /* glsl */ `
        uniform float px; attribute float hub; attribute float seed; varying float vH; varying float vS; varying float vA;
        void main() {
          vec4 wp = modelMatrix * vec4(position, 1.0);
          vA = smoothstep(-0.05, 0.25, dot(normalize(wp.xyz), normalize(cameraPosition - wp.xyz)));
          vH = hub; vS = seed; gl_PointSize = px / (hub > 0.5 ? 9.0 : 16.0);
          gl_Position = projectionMatrix * viewMatrix * wp;
        }`,
      fragmentShader: /* glsl */ `
        uniform float time; varying float vH; varying float vS; varying float vA;
        void main() {
          float d = length(gl_PointCoord - 0.5) * 2.0, p = fract(time / 2.4 + vS);
          float r = 0.3 + 0.65 * (1.0 - pow(1.0 - p, 3.0));
          float ring = smoothstep(0.07, 0.0, abs(d - r)) * (1.0 - p) * 0.8;
          float core = smoothstep(0.22, 0.14, d), glow = exp(-d * 5.0) * 0.9;
          vec3 col = mix(vec3(1.0, 0.56, 0.24), vec3(1.0, 0.9, 0.8), core);
          float a = max(max(core, glow), ring) * vA;
          if (a < 0.01) discard;
          gl_FragColor = vec4(col * (1.0 + vH * 0.4), a);
        ` + OUT,
    })));

    // comet heads riding each arc
    const heads = new THREE.BufferGeometry().setAttribute('position', new THREE.Float32BufferAttribute(new Float32Array(arcs.length * 3), 3));
    const headMat = new THREE.PointsMaterial({ color: '#fff4ea', transparent: true, depthWrite: false, blending: THREE.AdditiveBlending, sizeAttenuation: false, map: softDot() });
    globe.add(new THREE.Points(heads, headMat));
    const eio = t => (t < 0.5 ? 4 * t * t * t : 1 - (-2 * t + 2) ** 3 / 2);

    return c => {
      u.time.value = c.time;
      u.px.value = c.px;
      headMat.size = c.px / 140;
      const p = heads.attributes.position;
      arcPts.forEach((pts, k) => {
        const h = eio((((c.time / 3.6 + k * 0.37) % 1) + 1) % 1) * 1.3 - 0.1;
        const v = h < 0 || h > 1 ? new THREE.Vector3(0, 0, 0) : pts[Math.round(h * SEG)];
        p.setXYZ(k, v.x, v.y, v.z);
      });
      p.needsUpdate = true;
    };
  });
}
