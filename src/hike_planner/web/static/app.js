// Swiss hike planner page.
// 1. The question goes to the agent (/api/options); route cards appear as soon as it searches.
// 2. Clicking a card draws the route; clicking the route line shows its elevation profile.
// 3. Opening a card also looks up the trains from the home page's place and day
//    (/api/trip): no model, no cost.

const $ = (id) => document.getElementById(id);
const COLORS = { hike: "#d4007a", train: "#1f5fbf", bus: "#e6a700", cable: "#d0101c", walk: "#6b6b6b" };

// ---------- map ----------

const WMTS = "https://wmts.geo.admin.ch/1.0.0";
// Explicit limits: otherwise Leaflet takes them from the tile layers, and the trails overlay starts at 14.
const map = L.map("map", { zoomControl: true, minZoom: 6, maxZoom: 18 }).setView([46.8, 8.23], 8);
// swisstopo draws its tiles for high-density screens: detectRetina loads the next zoom
// level at half size there, so labels have a normal size.
const geoTiles = (id, ext, options = {}) => L.tileLayer(
  `${WMTS}/${id}/default/current/3857/{z}/{x}/{y}.${ext}`,
  { maxZoom: 18, detectRetina: true, attribution: '&copy; <a href="https://www.swisstopo.admin.ch/">swisstopo</a>', ...options },
);
const swisstopo = (layer, ext, options = {}) => geoTiles(`ch.swisstopo.${layer}`, ext, options);
// Plain: the national map in light grey, so the hike and the trains stand out; the
// marked trails only once zoomed in. Detailed: the colour map with every trail.
const BASEMAPS = {
  plain: L.layerGroup([
    swisstopo("pixelkarte-grau", "jpeg", { className: "plain-tiles" }),
    swisstopo("swisstlm3d-wanderwege", "png", { minZoom: 14, opacity: 0.45 }),
  ]),
  detailed: L.layerGroup([
    swisstopo("pixelkarte-farbe", "jpeg"),
    swisstopo("swisstlm3d-wanderwege", "png", { opacity: 0.7 }),
  ]),
  // Hikerli: swisstopo's vector light map, tuned (see map_style.py) and drawn by MapLibre,
  // which loads only when this map is shown (see showHikerliMap).
  hikerli: L.layerGroup([swisstopo("swisstlm3d-wanderwege", "png", { minZoom: 14, opacity: 0.45 })]),
};
const WEBGL = (() => {
  try { return !!document.createElement("canvas").getContext("webgl2"); } catch { return false; }
})();
let basemap = WEBGL ? "hikerli" : "plain";
try {
  const saved = localStorage.getItem("hikerli.map");
  if (saved in BASEMAPS && (saved !== "hikerli" || WEBGL)) basemap = saved;
} catch { /* the default */ }
const choices = { [t("Plain map")]: BASEMAPS.plain, [t("Detailed map")]: BASEMAPS.detailed };
if (WEBGL) choices[t("Hikerli map")] = BASEMAPS.hikerli;
// For ski touring: the slopes of 30° and more in the SLF's classes (shown with a ski tour),
// the ski routes, and the wildlife rest areas to keep out of.
const OVERLAYS = {
  slopes: null, // set below: drawn inside the Hikerli map when it is shown
  skiRoutes: geoTiles("ch.swisstopo-karto.skitouren", "png", { opacity: 0.8, minZoom: 10 }),
  wildlife: geoTiles("ch.bafu.wrz-wildruhezonen_portal", "png", { opacity: 0.6, attribution: "&copy; BAFU" }),
};
// The slopes of 30° and more. On the Hikerli map they are drawn into the map itself, under
// the roads, icons and names, cleaned and in soft colours (see styleSlopes); on the plain
// map, swisstopo's own tiles.
// On the plain map: the same drawing, made in canvas tiles.
const PlainSlopes = L.GridLayer.extend({
  createTile(coords, done) {
    const tile = document.createElement("canvas");
    tile.width = tile.height = 256;
    styledSlopes(coords.z, coords.x, coords.y)
      .then((canvas) => { if (canvas) tile.getContext("2d").drawImage(canvas, 0, 0); done(null, tile); })
      .catch((error) => done(error, tile));
    return tile;
  },
});
const plainSlopes = new PlainSlopes({ maxNativeZoom: 17, maxZoom: 18, minZoom: 9, className: "slope-tiles" });
const SlopeLayer = L.Layer.extend({
  onAdd() { this.shown = true; syncSlopes(); return this; },
  onRemove() { this.shown = false; syncSlopes(); return this; },
  getAttribution() { return '&copy; <a href="https://www.swisstopo.admin.ch/">swisstopo</a>'; },
});
OVERLAYS.slopes = new SlopeLayer();
// Ibex wandering about the high summits of the Hikerli map: decoration, not data.
const IbexLayer = L.Layer.extend({
  onAdd() { this.shown = true; remember("hikerli.ibex", "on"); syncIbex(); return this; },
  onRemove() { this.shown = false; remember("hikerli.ibex", "off"); syncIbex(); return this; },
});
OVERLAYS.ibex = new IbexLayer();
L.control.layers(choices, {
  [t("Slopes over 30°")]: OVERLAYS.slopes,
  [t("Ski routes")]: OVERLAYS.skiRoutes,
  [t("Wildlife rest areas")]: OVERLAYS.wildlife,
  [t("Ibex")]: OVERLAYS.ibex,
}, { position: "topright" }).addTo(map);
// On unless the visitor turned them off; after this script has run (the ibex code is below).
queueMicrotask(() => {
  let off = false;
  try { off = localStorage.getItem("hikerli.ibex") === "off"; } catch { /* default: on */ }
  if (!off) OVERLAYS.ibex.addTo(map);
});
map.on("baselayerchange", (e) => {
  const name = Object.keys(BASEMAPS).find((k) => BASEMAPS[k] === e.layer);
  try { localStorage.setItem("hikerli.map", name); } catch { /* not remembered */ }
  mapSeason();
  syncSlopes();
  syncIbex();
});
map.createPane("hikerliMap").style.zIndex = 150; // under the trail tiles (tilePane is 200)
BASEMAPS.hikerli.on("add", showHikerliMap);

// ---------- the Hikerli map: lazy loading, icons, seasons ----------

const MAPLIBRE = "https://cdn.jsdelivr.net/npm/maplibre-gl@5.24.1/dist/maplibre-gl";
const BRIDGE = "https://cdn.jsdelivr.net/npm/@maplibre/maplibre-gl-leaflet@0.1.4/leaflet-maplibre-gl.js";
// Each icon has a snowy twin for the winter map: "hikerli-chalet" and "hikerli-chalet-snow".
const ICONS = Object.fromEntries(["chalet", "village", "town", "church", "firs", "houses", "houses-few", "houses-fewer"]
  .flatMap((name) => [[`hikerli-${name}`, name], [`hikerli-${name}-snow`, `${name}-snow`]])
  .concat(["stand", "walk1", "walk2", "walk3", "graze"].flatMap((pose) => ["left", "right"].map((side) => `ibex-${pose}-${side}`)).map((n) => [n, n]))
  .concat([["ibex-print", "ibex-print"]]));
const ELEVATION_CREDIT = "Elevation: Mapzen, AWS Terrain Tiles";
const hikerli = { layer: null, edition: null, line: null, loading: null };

function loadScript(src) {
  return new Promise((resolve, reject) => {
    document.head.append(Object.assign(document.createElement("script"), { src, onload: resolve, onerror: reject }));
  });
}

async function loadIcons() {
  const icons = {};
  await Promise.all(Object.entries(ICONS).map(async ([id, file]) => {
    const image = new Image();
    image.src = `/static/map/icons/${file}.svg`;
    await image.decode();
    icons[id] = image;
  }));
  return icons;
}

// The drawing library is about 1 MB: it loads the first time this map is shown.
async function showHikerliMap() {
  if (hikerli.layer) return;
  try {
    hikerli.loading ??= (async () => {
      document.head.append(Object.assign(document.createElement("link"), { rel: "stylesheet", href: `${MAPLIBRE}.css` }));
      await loadScript(`${MAPLIBRE}.js`);
      await loadScript(BRIDGE);
      maplibregl.addProtocol("slopes", loadSlopeTile);
      return loadIcons();
    })();
    const icons = await hikerli.loading;
    if (hikerli.layer || !map.hasLayer(BASEMAPS.hikerli)) return;
    hikerli.edition = season().edition;
    hikerli.layer = L.maplibreGL({
      style: `/static/map/${hikerli.edition}.json`, pane: "hikerliMap",
      attributionControl: { customAttribution: "" }, // swisstopo is credited by the trail tiles
    });
    BASEMAPS.hikerli.addLayer(hikerli.layer);
    const gl = hikerli.layer.getMaplibreMap();
    // The styles name the icons; MapLibre asks for each one, after every change of style too.
    gl.on("styleimagemissing", (e) => {
      if (icons[e.id] && !gl.hasImage(e.id)) gl.addImage(e.id, icons[e.id], { pixelRatio: 2 });
    });
    gl.on("style.load", () => { applySnowLine(); syncSlopes(); syncIbex(); });
    gl.on("moveend", () => ibex.layerOn && placeHerds());
    mapSeason();
  } catch {
    hikerli.loading = null; // offline or blocked: keep the plain map
    map.removeLayer(BASEMAPS.hikerli);
    BASEMAPS.plain.addTo(map);
  }
}

// ---------- slopes of 30° and more, as drawn on the Hikerli map ----------

const SLOPE_TILES = `${WMTS}/ch.swisstopo.hangneigung-ueber_30/default/current/3857`;
// swisstopo's legend colours, each to a band: 30–35°, 35–40°, 40° and more.
const SLOPE_LEGEND = [[242, 229, 10, 1], [244, 111, 36, 2], [222, 5, 91, 3], [200, 137, 187, 3], [75, 75, 75, 3]];
const SLOPE_BANDS = [null, [240, 206, 70, 0.26], [236, 142, 60, 0.34], [198, 70, 86, 0.38]];
// Smoothing in tile pixels: about 22 m around each point, so shapes narrower than about
// 45 m go and edges round off the same at every zoom; zoomed out, at least 6 px (about
// 40 m at zoom 14), so the overview stays simple.
const smoothRadius = (z) => Math.max(6, Math.round(22 / (156543 * Math.cos(46.8 * Math.PI / 180) / 2 ** z)));

// The legend, in the same colours, rim and hatching as the drawing; shown with the layer.
const slopeLegend = L.control({ position: "bottomright" });
slopeLegend.onAdd = () => {
  const box = L.DomUtil.create("div", "slope-legend");
  const row = (k, label) => {
    const [r, g, b, a] = SLOPE_BANDS[k];
    const over = (c) => Math.round(255 - (255 - c) * Math.min(1, a * 2)); // twice as strong, on white
    return `<li><i class="swatch band-${k}" style="--fill:rgb(${over(r)},${over(g)},${over(b)});--rim:rgb(${r * 0.7 | 0},${g * 0.7 | 0},${b * 0.7 | 0})"></i>${label}</li>`;
  };
  box.innerHTML = `<b>${t("Slopes over 30°")}</b><ul>${row(1, "30–35°")}${row(2, "35–40°")}${row(3, t("40° and more"))}</ul>`;
  return box;
};

function syncSlopes() {
  const want = Boolean(OVERLAYS.slopes?.shown);
  if (want) slopeLegend.addTo(map);
  else slopeLegend.remove();
  const gl = map.hasLayer(BASEMAPS.hikerli) ? hikerli.layer?.getMaplibreMap() : null;
  if (gl && !gl.isStyleLoaded()) {
    gl.once("idle", syncSlopes); // still loading: once it is drawn
  } else if (gl) {
    if (want && !gl.getLayer("slopes")) {
      if (!gl.getSource("slopes")) {
        gl.addSource("slopes", { type: "raster", tiles: ["slopes://{z}/{x}/{y}"], tileSize: 256, minzoom: 9, maxzoom: 17 });
      }
      gl.addLayer({ id: "slopes", type: "raster", source: "slopes", paint: { "raster-resampling": "linear", "raster-fade-duration": 0 } },
        gl.getLayer("forest_firs") ? "forest_firs" : undefined); // under firs, chalets, water, roads and names
    } else if (!want && gl.getLayer("slopes")) {
      gl.removeLayer("slopes");
    }
  }
  if (want && !gl) plainSlopes.addTo(map);
  else map.removeLayer(plainSlopes);
}

// One tile of swisstopo's slopes, redrawn; null where there is none (outside Switzerland,
// or no steep slope at all). It is smoothed with a margin from its eight neighbours, so
// the shapes run on across tile edges without seams.
async function fetchSlopeBitmap(z, x, y, signal) {
  const response = await fetch(`${SLOPE_TILES}/${z}/${x}/${y}.png`, { signal });
  return response.ok ? createImageBitmap(await response.blob()) : null;
}

async function styledSlopes(z, x, y, signal) {
  const size = 256, margin = smoothRadius(z) + 2;
  const around = [-1, 0, 1].flatMap((dy) => [-1, 0, 1].map((dx) => [dx, dy]));
  const bitmaps = await Promise.all(around.map(([dx, dy]) => fetchSlopeBitmap(z, x + dx, y + dy, signal).catch(() => null)));
  if (!bitmaps[4]) return null;
  const wide = size + 2 * margin;
  const work = new OffscreenCanvas(wide, wide);
  const wctx = work.getContext("2d", { willReadFrequently: true });
  around.forEach(([dx, dy], i) => {
    if (bitmaps[i]) wctx.drawImage(bitmaps[i], margin + dx * size, margin + dy * size, size, size);
  });
  const image = wctx.getImageData(0, 0, wide, wide);
  styleSlopes(image.data, wide, smoothRadius(z));
  wctx.putImageData(image, 0, 0);
  const canvas = new OffscreenCanvas(size, size);
  canvas.getContext("2d").drawImage(work, margin, margin, size, size, 0, 0, size, size);
  return canvas;
}

let emptyTile = null;
async function loadSlopeTile(params, abort) {
  const [z, x, y] = params.url.slice("slopes://".length).split("/").map(Number);
  const canvas = await styledSlopes(z, x, y, abort.signal);
  if (!canvas) {
    emptyTile ??= await (await new OffscreenCanvas(1, 1).convertToBlob()).arrayBuffer();
    return { data: emptyTile.slice(0) };
  }
  return { data: await (await canvas.convertToBlob({ type: "image/png" })).arrayBuffer() };
}

// swisstopo's pixels to soft shapes: each pixel to its band, every band smoothed (a box
// average, kept where at least half is steep: specks go, edges round), then drawn with a
// darker rim, and the steepest band hatched.
function styleSlopes(px, size, radius) {
  const n = size * size;
  const band = new Uint8Array(n);
  for (let i = 0; i < n; i++) {
    if (px[i * 4 + 3] < 100) continue;
    let best = 0, nearest = 6000;
    for (const [r, g, b, k] of SLOPE_LEGEND) {
      const d = (px[i * 4] - r) ** 2 + (px[i * 4 + 1] - g) ** 2 + (px[i * 4 + 2] - b) ** 2;
      if (d < nearest) { nearest = d; best = k; }
    }
    band[i] = best;
  }
  const out = new Uint8Array(n);
  for (let k = 1; k <= 3; k++) {
    const kept = smoothBand(band, k, size, radius);
    for (let i = 0; i < n; i++) if (kept[i]) out[i] = k;
  }
  for (let y = 0; y < size; y++) {
    for (let x = 0; x < size; x++) {
      const i = y * size + x, k = out[i];
      let [r, g, b, a] = k ? SLOPE_BANDS[k] : [0, 0, 0, 0];
      if (k) {
        const rim = (x > 0 && out[i - 1] < k) || (x < size - 1 && out[i + 1] < k)
          || (y > 0 && out[i - size] < k) || (y < size - 1 && out[i + size] < k);
        if (rim) { r *= 0.8; g *= 0.8; b *= 0.8; a += 0.25; } // a pencil outline
        else if (k === 3 && (x - y + 4096) % 16 === 0) { r *= 0.75; g *= 0.75; b *= 0.75; a += 0.22; } // light hatching; 16 divides 256, so it runs on across tiles
      }
      px[i * 4] = r; px[i * 4 + 1] = g; px[i * 4 + 2] = b; px[i * 4 + 3] = Math.round(a * 255);
    }
  }
}

function smoothBand(band, k, size, radius) {
  const w = size + 1, sum = new Uint32Array(w * w); // summed-area table of band >= k
  for (let y = 0; y < size; y++) {
    let row = 0;
    for (let x = 0; x < size; x++) {
      row += band[y * size + x] >= k ? 1 : 0;
      sum[(y + 1) * w + x + 1] = sum[y * w + x + 1] + row;
    }
  }
  const kept = new Uint8Array(size * size);
  for (let y = 0; y < size; y++) {
    const y0 = Math.max(0, y - radius), y1 = Math.min(size, y + radius + 1);
    for (let x = 0; x < size; x++) {
      const x0 = Math.max(0, x - radius), x1 = Math.min(size, x + radius + 1);
      const total = sum[y1 * w + x1] - sum[y0 * w + x1] - sum[y1 * w + x0] + sum[y0 * w + x0];
      kept[y * size + x] = 2 * total >= (y1 - y0) * (x1 - x0) ? 1 : 0;
    }
  }
  return kept;
}

// ---------- ibex on the high summits ----------
// A few ibex live near the summits over 2000 m in view (the same ones each time: the
// choice is seeded by the peak). They wander, stop, graze, and leave hoof prints that
// fade. Never near the hike's line, only zoomed in, still when the visitor asks for
// reduced motion, and paused in a hidden tab.

const IBEX = {
  minZoom: 12, maxAnimals: 8, homeM: 250, avoidPx: 40, speedPx: 4,
  printEveryPx: 6, printLifeS: 60, maxPrints: 500, stepMs: 220,
  restMs: [6000, 16000], walkChance: 0.5, // after a rest, half the time they stay a while longer
};
const ibex = { layerOn: false, animals: [], prints: [], avoid: [], frame: null, last: 0 };
const stillMotion = matchMedia("(prefers-reduced-motion: reduce)");

function remember(key, value) { try { localStorage.setItem(key, value); } catch { /* not kept */ } }

function ibexMap() {
  return map.hasLayer(BASEMAPS.hikerli) ? hikerli.layer?.getMaplibreMap() : null;
}

function syncIbex() {
  const gl = ibexMap();
  ibex.layerOn = Boolean(OVERLAYS.ibex?.shown && gl);
  if (!gl) return stopIbex();
  if (!gl.isStyleLoaded()) { gl.once("idle", syncIbex); return; }
  if (!gl.getSource("ibex")) {
    gl.addSource("ibex", { type: "geojson", data: emptyCollection() });
    gl.addSource("ibex-prints", { type: "geojson", data: emptyCollection() });
    const before = gl.getLayer("churches") ? "churches" : undefined; // under every name
    gl.addLayer({
      id: "ibex-prints", type: "symbol", source: "ibex-prints", minzoom: IBEX.minZoom,
      layout: { "icon-image": "ibex-print", "icon-size": ["interpolate", ["linear"], ["zoom"], 12, 1.1, 16, 2], "icon-rotate": ["get", "rot"], "icon-rotation-alignment": "map",
        "icon-allow-overlap": true, "icon-ignore-placement": true },
      paint: { "icon-opacity": ["get", "o"] },
    }, before);
    gl.addLayer({
      id: "ibex", type: "symbol", source: "ibex", minzoom: IBEX.minZoom,
      layout: { "icon-image": ["get", "icon"], "icon-anchor": "bottom", "icon-allow-overlap": true, "icon-ignore-placement": true,
        "icon-size": ["interpolate", ["linear"], ["zoom"], 12, 1, 15, 1.4, 17, 1.8] },
    }, before);
  }
  for (const id of ["ibex", "ibex-prints"]) gl.setLayoutProperty(id, "visibility", ibex.layerOn ? "visible" : "none");
  if (ibex.layerOn) { placeHerds(); gl.once("idle", placeHerds); startIbex(); } else stopIbex(); // peaks arrive with the tiles
}

const emptyCollection = () => ({ type: "FeatureCollection", features: [] });

// A number in [0, 1) from a peak, so its herd is the same at every visit.
function seeded(seed) {
  let h = 2166136261;
  for (const c of seed) h = Math.imul(h ^ c.charCodeAt(0), 16777619);
  return () => { h = Math.imul(h ^ (h >>> 15), 2246822507); h = Math.imul(h ^ (h >>> 13), 3266489909); return ((h ^= h >>> 16) >>> 0) / 4294967296; };
}

const metresPerPixel = (gl) => 156543.03 * Math.cos(gl.getCenter().lat * Math.PI / 180) / 2 ** gl.getZoom();
const tooNearHike = (gl, lngLat) => {
  const p = gl.project(lngLat);
  return ibex.avoid.some(([lat, lon]) => {
    const q = gl.project([lon, lat]);
    return Math.hypot(p.x - q.x, p.y - q.y) < IBEX.avoidPx;
  });
};

function placeHerds() {
  const gl = ibexMap();
  if (!gl || !ibex.layerOn) return;
  if (gl.getZoom() < IBEX.minZoom) { ibex.animals = []; return; }
  const bounds = gl.getBounds();
  const peaks = gl.querySourceFeatures("base_v1.0.0", { sourceLayer: "mountain_peak" })
    .filter((f) => Number(f.properties.ele) >= 2000 && bounds.contains(f.geometry.coordinates))
    .map((f) => ({ key: `${f.properties["name:latin"] || ""}${f.geometry.coordinates.map((c) => c.toFixed(3))}`, at: f.geometry.coordinates }));
  const unique = [...new Map(peaks.map((p) => [p.key, p])).values()].sort((a, b) => (a.key < b.key ? -1 : 1));
  // Every third peak or so has a herd, chosen by the peak itself.
  const homes = unique.filter((p) => seeded(p.key)() < 0.35);
  const keep = ibex.animals.filter((a) => homes.some((h) => h.key === a.home.key));
  const animals = [...keep];
  for (const home of homes) {
    if (animals.length >= IBEX.maxAnimals) break;
    if (animals.some((a) => a.home.key === home.key)) continue;
    const random = seeded(home.key + "herd");
    const size = 1 + Math.floor(random() * 3); // 1 to 3 together
    for (let i = 0; i < size && animals.length < IBEX.maxAnimals; i++) {
      const start = offset(home.at, random() * 360, (0.25 + random() * 0.6) * IBEX.homeM);
      if (tooNearHike(gl, start)) continue;
      animals.push({ home, at: start, target: null, heading: random() * 360, mode: "stand", until: 0, step: 0, sincePrint: 0, foot: 0, random });
    }
  }
  ibex.animals = animals;
  drawIbex(gl);
}

// A point `metres` from `[lon, lat]` towards `bearing` degrees (flat Earth: a few hundred metres).
function offset([lon, lat], bearing, metres) {
  const rad = bearing * Math.PI / 180;
  return [lon + metres * Math.sin(rad) / (111320 * Math.cos(lat * Math.PI / 180)), lat + metres * Math.cos(rad) / 110540];
}

function startIbex() {
  if (ibex.frame || stillMotion.matches) return;
  const tick = (now) => {
    ibex.frame = requestAnimationFrame(tick);
    if (document.hidden || now - ibex.last < 50) return; // about 20 frames a second is plenty
    const dt = Math.min(0.25, (now - (ibex.last || now)) / 1000);
    ibex.last = now;
    const gl = ibexMap();
    if (gl && gl.getZoom() >= IBEX.minZoom) { moveIbex(gl, now, dt); drawIbex(gl, now); }
  };
  ibex.frame = requestAnimationFrame(tick);
}

function stopIbex() {
  if (ibex.frame) cancelAnimationFrame(ibex.frame);
  ibex.frame = null;
  ibex.last = 0;
  const gl = ibexMap();
  if (gl?.getSource("ibex")) { gl.getSource("ibex").setData(emptyCollection()); gl.getSource("ibex-prints").setData(emptyCollection()); }
}

function moveIbex(gl, now, dt) {
  const mpp = metresPerPixel(gl);
  for (const a of ibex.animals) {
    if (a.mode !== "walk") {
      if (now < a.until) continue;
      if (a.random() > IBEX.walkChance) { a.until = now + IBEX.restMs[0]; continue; } // not yet
      // Rested: off to somewhere else near home, not across the hike.
      for (let tries = 0; tries < 6; tries++) {
        const target = offset(a.home.at, a.random() * 360, a.random() * IBEX.homeM);
        if (!tooNearHike(gl, target)) { a.target = target; a.mode = "walk"; break; }
      }
      if (a.mode !== "walk") a.until = now + 3000;
      continue;
    }
    const p = gl.project(a.at), q = gl.project(a.target);
    const dx = q.x - p.x, dy = q.y - p.y, left = Math.hypot(dx, dy);
    const stride = IBEX.speedPx * dt;
    if (left <= stride) {
      a.at = a.target;
      a.mode = a.random() < 0.6 ? "graze" : "stand";
      a.until = now + IBEX.restMs[0] + a.random() * (IBEX.restMs[1] - IBEX.restMs[0]);
      continue;
    }
    a.heading = (Math.atan2(dx, -dy) * 180 / Math.PI + 360) % 360;
    const moved = gl.unproject([p.x + dx / left * stride, p.y + dy / left * stride]);
    a.at = [moved.lng, moved.lat];
    a.step = Math.floor(now / IBEX.stepMs) % 4;
    a.sincePrint += stride;
    if (a.sincePrint >= IBEX.printEveryPx) {
      a.sincePrint = 0;
      a.foot = 1 - a.foot; // left, right, left: a track
      const side = offset(a.at, a.heading + (a.foot ? 90 : -90), 2.5 * mpp);
      ibex.prints.push({ at: side, rot: a.heading, born: now });
    }
  }
  const oldest = now - IBEX.printLifeS * 1000;
  ibex.prints = ibex.prints.filter((pr) => pr.born > oldest).slice(-IBEX.maxPrints);
}

function drawIbex(gl, now = performance.now()) {
  const pose = (a) => (a.mode === "walk" ? ["walk1", "walk2", "walk3", "walk2"][a.step] : a.mode);
  gl.getSource("ibex")?.setData({
    type: "FeatureCollection",
    features: ibex.animals.map((a) => ({
      type: "Feature", geometry: { type: "Point", coordinates: a.at },
      properties: { icon: `ibex-${pose(a)}-${a.heading > 180 ? "left" : "right"}` },
    })),
  });
  gl.getSource("ibex-prints")?.setData({
    type: "FeatureCollection",
    features: ibex.prints.map((pr) => ({
      type: "Feature", geometry: { type: "Point", coordinates: pr.at },
      properties: { rot: pr.rot, o: Math.max(0, 1 - ((now - pr.born) / (IBEX.printLifeS * 1000)) ** 2) }, // fade late
    })),
  });
}

// Winter from the snow line: typical for the month, moved by the opened hike's forecast
// (snow on the ground at its highest point, or none). An estimate, and the page says so.
const SNOW_LINE_BY_MONTH = [900, 1000, 1300, 1700, 2200, 2600, 3000, 3000, 2800, 2200, 1500, 1000];
function season() {
  const day = state.day || $("day").value || nextSaturday();
  let line = SNOW_LINE_BY_MONTH[Number(day.slice(5, 7)) - 1];
  const f = state.details[state.view]?.forecast;
  if (f) line = f.snow_depth_cm >= 1 ? Math.min(line, f.elevation_m - 50) : Math.max(line, f.elevation_m + 100);
  line = Math.round(line / 50) * 50;
  return { edition: line < 2000 ? "winter" : "summer", line };
}

function mapSeason() {
  if (!WEBGL) return;
  const { edition, line } = season();
  const shown = map.hasLayer(BASEMAPS.hikerli);
  $("snow-note").hidden = !(shown && edition === "winter");
  $("snow-note").textContent = t("Snow above about {m} m: an estimate from the season and the forecast.", { m: line });
  hikerli.line = line;
  const gl = hikerli.layer?.getMaplibreMap();
  if (!gl) return;
  if (edition !== hikerli.edition) {
    hikerli.edition = edition;
    gl.setStyle(`/static/map/${edition}.json`, { diff: false }); // style.load then sets the line
  } else {
    applySnowLine();
  }
  map.attributionControl.removeAttribution(ELEVATION_CREDIT);
  if (shown && edition === "winter") map.attributionControl.addAttribution(ELEVATION_CREDIT);
}

// Same expression as snow_colors in map_style.py: white above the line, fading in over 150 m.
function applySnowLine() {
  const gl = hikerli.layer?.getMaplibreMap();
  if (!gl?.getLayer("snow") || hikerli.line == null) return;
  gl.setPaintProperty("snow", "color-relief-color", [
    "interpolate", ["linear"], ["elevation"],
    hikerli.line - 150, "rgba(255, 255, 255, 0)", hikerli.line, "rgba(255, 255, 255, 0.8)",
  ]);
}

const pinsLayer = L.layerGroup().addTo(map);
const routeLayer = L.layerGroup().addTo(map);
const closureLayer = L.layerGroup().addTo(map); // closed trails and diversions near the hike
const tripLayer = L.layerGroup().addTo(map);
let cursor = null; // marker that follows the elevation chart

// ---------- language ----------

translatePage();
$("lang").value = LANG;
$("lang").addEventListener("change", (e) => setLang(e.target.value));

// ---------- state ----------

const state = {
  routes: [],        // cards shown, in order
  picked: false,     // true once the model has chosen its options
  origin: null,
  day: null,
  selected: null,    // route id
  details: {},       // route id -> /api/routes response
  trips: {},         // route id -> { data, out, back, dir, time }: picked connections, direction shown
  travel: "transit", // or "car": then the cards offer directions instead of connections
  form: null,        // the form as submitted, saved with the answer in the history
};

// The base map goes on once the state exists: adding it sets the season from the day.
BASEMAPS[basemap].addTo(map);

// ---------- prompt ----------

$("day").value = nextSaturday();
$("day").min = new Date().toISOString().slice(0, 10);
$("day").addEventListener("change", mapSeason);

const picked = (name) => document.querySelector(`input[name="${name}"]:checked`).value;
const SKI_PLACEHOLDER = "Anything else? e.g. a quiet summit, powder on north slopes, near Davos";
function showActivity() {
  const ski = picked("activity") === "ski";
  document.body.classList.toggle("ski", ski);
  const box = $("question");
  box.dataset.hikePlaceholder ??= box.placeholder; // already translated by translatePage
  box.placeholder = ski ? t(SKI_PLACEHOLDER) : box.dataset.hikePlaceholder;
}
document.querySelectorAll('input[name="activity"]').forEach((input) => input.addEventListener("change", showActivity));
showActivity(); // the browser may restore the choice on reload

// The form's choices become a precise request: the agent maps each sentence onto its
// search filters (travel_from, max_travel_hours, cantons, ascent, walking time).
function composeQuestion() {
  if (picked("activity") === "ski") return composeSkiQuestion();
  const from = $("from").value.trim();
  const reach = $("reach").value;
  const day = $("day").value;
  const car = picked("travel") === "car";
  const parts = [`A day hike on ${formatDay(day)} (${day}).`];
  if (car) {
    parts.push(`Going by car from ${from}: the hike must be a loop that ends where it starts, where the car is parked. ` +
      "Official routes are mostly one-way: search once with shape round_trip, and if few match, build loops with plan_loop.");
    if (reach) parts.push(`Keep the start within about ${reach} h drive of ${from}; as a stand-in use travel_from "${from}" with max_travel_hours ${+reach * 1.5}.`);
  } else {
    parts.push(`Going by public transport from ${from}, so start and end must be near a stop.`);
    if (reach) parts.push(`The start must be at most ${reach} h by public transport from ${from} (travel_from "${from}", max_travel_hours ${reach}).`);
  }
  if ($("canton").value) parts.push(`Only in canton ${$("canton").value}.`);
  parts.push({
    easy: "Easy: about 200 m of climbing, at most 400 m.",
    medium: "Medium: 500 to 1000 m of climbing.",
    hard: "Hard: more than 1000 m of climbing.",
  }[picked("level")]);
  const hours = { short: "under 2 hours", half: "2 to 4 hours", long: "4 to 6 hours" }[picked("hours")];
  if (hours) parts.push(`Walking time ${hours}.`);
  const extra = $("question").value.trim();
  if (extra) parts.push(`Other wishes: "${extra}"`);
  if (LANG !== "en") parts.push(`Write the answer and each option's reason in ${LANG_NAMES[LANG]}.`);
  return parts.join(" ");
}
// A ski tour: up and down the same way, so a car or a stop at the start both work.
function composeSkiQuestion() {
  const from = $("from").value.trim();
  const reach = $("reach").value;
  const day = $("day").value;
  const parts = [`A ski tour on ${formatDay(day)} (${day}): search with search_ski_tours, day "${day}".`];
  if (picked("travel") === "car") {
    parts.push(`Going by car from ${from}, parking at the start.`);
    if (reach) parts.push(`Keep the start within about ${reach} h drive of ${from}; as a stand-in use travel_from "${from}" with max_travel_hours ${+reach * 1.5}.`);
  } else {
    parts.push(`Going by public transport from ${from}, so the tour must start near a stop.`);
    if (reach) parts.push(`The start must be at most ${reach} h by public transport from ${from} (travel_from "${from}", max_travel_hours ${reach}).`);
  }
  if ($("canton").value) parts.push(`Only in canton ${$("canton").value}.`);
  parts.push({
    easy: 'Easy: SAC grade L or WS (max_grade "WS"), at most 800 m of climbing.',
    medium: 'Medium: up to SAC grade ZS (max_grade "ZS"), 700 to 1300 m of climbing.',
    hard: 'Hard: up to SAC grade S (max_grade "S"), more than 1200 m of climbing.',
  }[picked("level")]);
  const extra = $("question").value.trim();
  if (extra) parts.push(`Other wishes: "${extra}"`);
  if (LANG !== "en") parts.push(`Write the answer and each option's reason in ${LANG_NAMES[LANG]}.`);
  return parts.join(" ");
}
$("question").addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); $("ask").requestSubmit(); }
});

// ---------- questions left and sign-in ----------
// Anonymous visitors get a free question; then an account keeps them asking (see auth.py).

const PENDING_KEY = "hikerli.pending";  // the question typed before signing in
let quota = null;

loadQuota().then(resumePending);
async function loadQuota() {
  try { quota = await (await fetch("/api/quota")).json(); } catch { return; /* not essential */ }
  showQuota(quota.left);
  showAccount();
}
function showQuota(left) {
  if (left === null || left === undefined) return;
  if (quota) quota.left = left;
  $("quota").textContent = left === 0 && quota?.accounts && !quota.account ? t("Sign in to keep asking")
    : left === 0 ? t("No questions left today, come back tomorrow")
    : left === 1 ? t("1 question left today") : t("{n} questions left today", { n: left });
  $("quota").hidden = false;
}
function showAccount() {
  const box = $("account");
  box.hidden = !quota?.accounts;
  if (box.hidden) return;
  box.replaceChildren();
  if (quota.account) {
    const name = document.createElement("span");
    name.textContent = quota.account.name || t("Signed in");
    const out = Object.assign(document.createElement("a"), { href: "/auth/logout", textContent: t("Sign out") });
    box.append(name, " · ", out);
  } else {
    const link = Object.assign(document.createElement("a"), { href: signInUrl(), textContent: t("Sign in") });
    box.append(link);
  }
}
function signInUrl(register = false) {
  const next = encodeURIComponent(location.pathname + location.search.replace(/[?&]signin=failed/, "") + location.hash);
  return `/auth/login?next=${next}&lang=${LANG}${register ? "&register=1" : ""}`;
}
function needsSignIn() {
  return quota?.accounts && !quota.account && quota.left === 0;
}
function askToSignIn(question, form) {
  // Kept for the trip to Keycloak and back: it runs as soon as the visitor returns signed in.
  try { sessionStorage.setItem(PENDING_KEY, JSON.stringify({ question, form })); } catch { /* private mode */ }
  $("signin-text").textContent = t("You have had your free question. Sign in or create an account to ask {n} questions a day: your question will run as soon as you are back.", { n: quota?.per_day ?? 5 });
  $("signin-login").href = signInUrl();
  $("signin-register").href = signInUrl(true);
  $("signin-dialog").showModal();
}
$("signin-close").addEventListener("click", () => {
  try { sessionStorage.removeItem(PENDING_KEY); } catch { /* nothing kept */ }
  $("signin-dialog").close();
});
function resumePending() {
  if (new URLSearchParams(location.search).get("signin") === "failed") {
    history.replaceState(null, "", location.pathname + location.hash);
    showLimitDialog(t("Signing in did not work. Please try again."), t("Sign in"));
  }
  let pending = null;
  try { pending = JSON.parse(sessionStorage.getItem(PENDING_KEY) || "null"); } catch { /* none */ }
  if (!pending || !quota?.account) return;
  sessionStorage.removeItem(PENDING_KEY);
  runSearch(pending.question, pending.form);
}

$("ask").addEventListener("submit", (event) => {
  event.preventDefault();
  runSearch(composeQuestion(), readForm());
});

// A follow-up on the hikes shown: the same request plus what to change. It costs a question.
$("refine").addEventListener("submit", (event) => {
  event.preventDefault();
  const change = $("refine-text").value.trim();
  if (!change || !state.question) return;
  const shown = state.routes.map((r) => r.title).join("; ");
  const question = `${state.question}\n\nFollow-up: the hiker saw these suggestions (${shown}) and asks: "${change}". ` +
    "Search again with this change, keeping the rest of the request; suggest other hikes unless they ask to keep one.";
  const previous = loadSearches().find((e) => e.id === state.current);
  const form = { ...state.form, question: [state.form?.question?.trim(), change].filter(Boolean).join(" → ") };
  runSearch(question, form, previous);
});

async function runSearch(question, form, previous = null) {
  if (needsSignIn()) return askToSignIn(question, form);
  document.body.classList.replace("landing", "explore");
  setTimeout(() => map.invalidateSize(), 50);
  resetResults();
  Object.assign(state, { travel: form.travel, origin: form.from.trim(), day: form.day, form, question });
  document.body.classList.remove("editing");
  renderSummary();
  $("submit").disabled = true;
  setStatus(t("Reading your request"), true);
  try {
    await streamEvents("/api/options", { question }, handleEvent);
  } catch (err) {
    if (err.signIn) {
      setStatus("", false);
      if (previous) openSearch(previous);
      else document.body.classList.replace("explore", "landing");
      if (quota) quota.left = 0;
      askToSignIn(question, form);
    } else if (err.limitReached) {
      setStatus("", false);
      // Nothing new to show: back to the hikes before, or to the start page.
      if (previous) openSearch(previous);
      else document.body.classList.replace("explore", "landing");
      showLimitDialog(serverText(err.message));
    } else if (err instanceof TypeError) {
      // fetch and stream reads fail with a TypeError when the connection drops.
      showError(t("The connection was interrupted. Please try again."));
    } else {
      showError(serverText(err.message));
    }
  } finally {
    $("submit").disabled = false;
  }
}

async function streamEvents(url, body, onEvent) {
  const response = await fetch(url, {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  });
  if (!response.ok) {
    let detail = `Server error ${response.status}`;
    try { detail = (await response.json()).detail || detail; } catch { /* keep the status */ }
    throw Object.assign(new Error(detail), { limitReached: response.status === 429, signIn: response.status === 401 });
  }
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    let cut;
    while ((cut = buffer.indexOf("\n\n")) >= 0) {
      const raw = buffer.slice(0, cut);
      buffer = buffer.slice(cut + 2);
      const name = /^event: (.*)$/m.exec(raw)?.[1];
      if (!name) continue; // keep-alive comments from the server
      const data = JSON.parse(/^data: (.*)$/m.exec(raw)?.[1] ?? "null");
      onEvent(name, data);
    }
  }
}

function handleEvent(name, data) {
  if (name === "tool") {
    if (data.name === "search_routes") setStatus(t("Searching routes: “{q}”", { q: data.arguments.query }), true);
    else if (data.name === "search_ski_tours") setStatus(t("Searching ski tours and the avalanche bulletin: “{q}”", { q: data.arguments.query }), true);
    else if (data.name === "plan_custom_route") setStatus(t("Routing on the trail network: {places}", { places: data.arguments.places.join(" → ") }), true);
    else if (data.name === "plan_loop") setStatus(data.arguments.hours
      ? t("Building a loop from {start} (about {h} h)", { start: data.arguments.start, h: data.arguments.hours })
      : t("Building a loop from {start}", { start: data.arguments.start }), true);
    else if (data.name === "present_options") setStatus(t("Choosing the best options"), true);
  } else if (name === "routes" && !state.picked) {
    // Search results: show them right away as candidates, without duplicates.
    const known = new Set(state.routes.map((r) => r.id));
    state.routes.push(...data.routes.filter((r) => !known.has(r.id)));
    renderCards();
    setStatus(t("Found routes, choosing the best"), true);
  } else if (name === "options") {
    state.picked = true;
    state.origin ||= data.origin; // the form's place, not the agent's wording of it
    state.day = data.day;
    state.routes = data.options;
    renderSummary();
    renderCards();
  } else if (name === "done") {
    setStatus(data.answer || "", false);
    askFeedback(state.routes.length ? data.feedback : null);
    $("refine").hidden = !(state.routes.length && state.question && !state.demo);
    if (state.form && !state.demo && state.picked && state.routes.length) saveSearch(data.answer || "");
    showQuota(data.left);
    if (!state.routes.length) setStatus(data.answer || t("No routes found. Try rephrasing."), false);
  } else if (name === "error") {
    showError(serverText(data.message));
  }
}

// ---------- cards ----------

function resetResults() {
  Object.assign(state, {
    routes: [], picked: false, origin: null, day: null, selected: null, trips: {}, details: {},
    current: null, tabs: [], view: "list", leave: null,
  });
  $("cards").innerHTML = "";
  $("error").hidden = true;
  pinsLayer.clearLayers();
  routeLayer.clearLayers();
  closureLayer.clearLayers();
  tripLayer.clearLayers();
  hideElevation();
  renderTabs();
  showPane();
  askFeedback(null);
  $("refine").hidden = true;
  $("refine-text").value = "";
}

function setStatus(text, busy) {
  $("status").textContent = text;
  $("status").classList.toggle("busy", busy);
}

function showLimitDialog(message, title = t("See you tomorrow")) {
  $("limit-title").textContent = title;
  $("limit-text").textContent = message;
  $("limit-dialog").showModal();
}
$("limit-close").addEventListener("click", () => $("limit-dialog").close());

// Messages from the server are in English: translate the ones the page knows.
function serverText(message) {
  const used = /You have used your (\d+) questions? for today/.exec(message || "");
  if (used) return t("Thank you for using Hikerli! You have used your {n} questions for today. Come back tomorrow to keep planning your hikes.", { n: used[1] });
  return t(message || "");
}

function showError(message) {
  setStatus("", false);
  $("error").textContent = message;
  $("error").hidden = false;
}

// ---------- the search, folded once it has run ----------

// After a search the form folds into one line; "Change search" opens it again.
function renderSummary() {
  const f = state.form || readForm();
  const short = shortDay(state.day || f.day);
  $("summary-text").innerHTML = [
    f.activity === "ski" ? t("Ski tour") : "",
    `<b>${esc(f.from)}</b>${f.travel === "car" ? ` ${t("by car")}` : ""}`, esc(short), levelName(f.level),
    f.activity === "ski" ? "" : hoursName(f.hours), f.question?.trim() ? `“${esc(f.question.trim())}”` : "",
  ].filter(Boolean).join(" · ");
  mapSeason(); // the day may have changed
}
$("edit-search").addEventListener("click", () => {
  document.body.classList.add("editing");
  $("from").focus();
});

function renderCards() {
  $("cards").innerHTML = "";
  pinsLayer.clearLayers();
  const bounds = L.latLngBounds([]);
  state.routes.forEach((route, i) => {
    const li = $("card-template").content.firstElementChild.cloneNode(true);
    li.dataset.id = route.id;
    li.classList.toggle("candidate", !state.picked);
    li.querySelector(".num").textContent = i + 1;
    li.querySelector(".card-title").textContent = route.title;
    if (route.custom) li.querySelector(".card-title").insertAdjacentHTML("beforeend", ` <span class="tag" title="${t("Built on the marked trail network, not a signposted route")}">${t("Trail network")}</span>`);
    li.querySelector(".stats").innerHTML = statsHtml(route);
    li.querySelector(".why").textContent = route.why || "";
    // Mountain safety from the code, shown whatever the model wrote (alpine trail, winter snow).
    // nosemgrep: typescript.react.security.audit.react-unsanitized-method.react-unsanitized-method -- esc() below
    li.querySelector(".why").insertAdjacentHTML("afterend", (route.alerts || []).map((a) =>
      `<p class="alert card-alert ${a.level === "warn" ? "warn" : "info"}">${esc(alertText(a))}</p>`).join(""));
    li.querySelector(".card-head").addEventListener("click", () => selectRoute(route.id));
    $("cards").appendChild(li);

    const pin = L.marker([route.start_lat, route.start_lon], {
      icon: L.divIcon({ className: "", html: `<div class="pin ${state.picked ? "" : "candidate"}">${i + 1}</div>`, iconSize: [26, 26] }),
      title: route.title,
    }).on("click", () => selectRoute(route.id));
    pin.bindTooltip(esc(route.title), { direction: "top", offset: [0, -12] });
    pinsLayer.addLayer(pin);
    bounds.extend([route.start_lat, route.start_lon]);
  });
  // The model's final picks replace the search results: drop tabs of hikes it left out.
  const ids = new Set(state.routes.map((r) => r.id));
  state.tabs = state.tabs.filter((id) => ids.has(id));
  if (state.view !== "list" && !ids.has(state.view)) state.view = "list";
  renderTabs();
  markSelected(state.selected);
  if (state.view !== "list") showPane();
  else if (bounds.isValid()) map.fitBounds(bounds, { padding: [60, 60], maxZoom: 11 });
}

function statsHtml(r) {
  if (r.kind === "ski") return skiStatsHtml(r);
  return `<span><b>${r.distance_km}</b> km</span>` +
    `<span><b>+${r.ascent_m}</b> m / <b>−${r.descent_m}</b> m</span>` +
    `<span>⏱ <b>${duration(r.hiking_time_min)}</b></span>` +
    `<span>${t("highest")} <b>${r.max_alt_m}</b> m</span>` +
    (r.travel_min ? `<span title="${t("Public transport, Saturday morning")}"><b>${duration(r.travel_min)}</b> ${t("from {place}", { place: esc(r.travel_from) })}</span>` : "") +
    trailsHtml(r.trails);
}

// A ski tour: its SAC grade, the climb and time up, the top, and how much of the way up is steep.
// How a ski tour comes down: most the same way; a traverse to another place; or a descent
// elsewhere that the data does not draw.
function descentHtml(descent) {
  const kind = descent?.kind || "same_way";
  if (kind === "other_line") return `<span class="descent" title="${t("Down another way to another place")}">↘ ${t("traverse")}</span>`;
  if (kind === "elsewhere") return `<span class="descent warn" title="${t("The descent ends at another place and is not drawn: see the SAC description")}">↘ ${t("down elsewhere")}</span>`;
  return `<span class="descent" title="${t("Down the same way, back to the start")}">↩ ${t("same way down")}</span>`;
}

function skiStatsHtml(r) {
  const k = r.ski;
  return `<span class="grade" title="${t("SAC ski grade: L easy, WS moderate, ZS fairly hard, S hard")}">${esc(k.grade)}</span>` +
    `<span><b>+${r.ascent_m}</b> m</span>` +
    `<span title="${t("Time up")}">↑ <b>${duration(k.ascent_min)}</b></span>` +
    `<span>${t("top")} <b>${r.max_alt_m}</b> m</span>` +
    descentHtml(k.descent) +
    (k.steep_m ? `<span class="steep" title="${t("Way up on slopes of 30° and more (terrain estimate)")}"><b>${k.steep_m}</b> m ≥ 30°</span>`
      : `<span class="steep none">${t("under 30°")}</span>`) +
    (r.travel_min ? `<span title="${t("Public transport, Saturday morning")}"><b>${duration(r.travel_min)}</b> ${t("from {place}", { place: esc(r.travel_from) })}</span>` : "");
}

// Only the harder trail types are shown: yellow is the default.
const TRAIL_TYPES = { 1: ["mountain", "Mountain trail (red-white): needs sure footing"], 2: ["alpine", "Alpine trail (blue-white): experienced hikers only"] };
function trailsHtml(trails) {
  if (!trails) return "";
  return Object.entries(TRAIL_TYPES)
    .filter(([rank]) => (trails[rank] || 0) >= 100)
    .map(([rank, [name, title]]) => `<span class="trail trail-${name}" title="${t(title)}"><b>${(trails[rank] / 1000).toFixed(1)}</b> km ${t(name)}</span>`)
    .join("");
}

function markSelected(id) {
  document.querySelectorAll(".card").forEach((card) => card.classList.toggle("selected", card.dataset.id === id));
}

// ---------- tabs: the list of hikes, then one tab per hike opened ----------

const routeById = (id) => state.routes.find((r) => r.id === id);
// "Zürichsee-Rundweg (Rapperswil SG - Stäfa)" -> "Zürichsee-Rundweg": the tab keeps the name.
const shortTitle = (title) => title.replace(/\s*\(.*$/, "") || title;
const routeNumber = (id) => state.routes.findIndex((r) => r.id === id) + 1;

// Clicking a card or a pin opens the hike in its own tab and switches to it.
async function selectRoute(id) {
  if (!state.tabs.includes(id)) state.tabs.push(id);
  state.view = id;
  renderTabs();
  await showPane();
}

function closeTab(id) {
  const at = state.tabs.indexOf(id);
  state.tabs.splice(at, 1);
  if (state.view === id) state.view = state.tabs[Math.min(at, state.tabs.length - 1)] ?? "list";
  renderTabs();
  showPane();
}

function renderTabs() {
  const nav = $("tabs");
  nav.hidden = !state.tabs.length;
  const tab = (view, inner, closable) => `<span class="tab ${state.view === view ? "on" : ""}">
      <button type="button" role="tab" class="tab-open" data-view="${esc(view)}" aria-selected="${state.view === view}">${inner}</button>
      ${closable ? `<button type="button" class="tab-close" data-close="${esc(view)}" aria-label="${t("Close")}">×</button>` : ""}</span>`;
  const listName = state.routes.length && state.routes.every((r) => r.kind === "ski") ? t("Ski tours") : t("Hikes");
  nav.innerHTML = tab("list", `${listName} <span class="tab-count">${state.routes.length}</span>`, false) +
    state.tabs.map((id) => tab(id, `<span class="tab-num">${routeNumber(id)}</span><span class="tab-title" title="${esc(routeById(id)?.title || id)}">${esc(shortTitle(routeById(id)?.title || id))}</span>`, true)).join("");
  nav.querySelectorAll(".tab-open").forEach((b) => b.addEventListener("click", () => {
    state.view = b.dataset.view;
    renderTabs();
    showPane();
  }));
  nav.querySelectorAll(".tab-close").forEach((b) => b.addEventListener("click", () => closeTab(b.dataset.close)));
}

// Show the active tab; a hike's tab also puts the hike on the map.
async function showPane() {
  const list = state.view === "list";
  $("list-view").hidden = !list;
  $("hike-view").hidden = list;
  if (state.tabs.length) $("tabs").scrollIntoView({ block: "nearest" });
  if (list) { $("panel").scrollTop = 0; return; }
  const id = state.view;
  if (state.selected !== id) {
    state.selected = id;
    markSelected(id);
    tripLayer.clearLayers();
    hideElevation();
  }
  const view = $("hike-view");
  view.scrollTop = 0;
  $("panel").scrollTop = 0;
  if (!state.details[id]) {
    view.innerHTML = `<p class="trip-note">${t("Loading the route…")}</p>`;
    const query = new URLSearchParams({ lang: LANG, ...(state.day ? { day: state.day } : {}) });
    const response = await fetch(`/api/routes/${encodeURIComponent(id)}?${query}`);
    if (!response.ok) { view.innerHTML = `<p class="error">${t("Could not load this route.")}</p>`; return; }
    state.details[id] = await response.json();
  }
  if (state.view !== id) return; // another tab was opened meanwhile
  const d = state.details[id];
  drawRoute(d);
  renderHike(view, d);
}

// A hike's tab: what matters for the day first (getting there, weather), the rest folded.
function renderHike(view, d) {
  const r = routeById(d.id) || d;
  const weather = d.forecast
    ? `<p class="weather">${esc(weatherText(d.forecast))}</p>`
    : `<p class="trip-note">${t("No forecast for this day: forecasts cover today to about two weeks ahead.")}</p>`;
  const official = /^https:\/\//.test(d.source_url || "")
    ? `<a class="secondary" href="${esc(d.source_url)}" target="_blank" rel="noopener">${t(d.kind === "ski" ? "SAC route ↗" : "Official route ↗")}</a>`
    : `<span class="trip-note">${t("Built on the marked trail network")}</span>`;
  view.innerHTML = `
    <header class="hike-head">
      <span class="num">${routeNumber(d.id) || ""}</span>
      <div>
        <h2>${esc(r.title)}</h2>
        <div class="stats">${statsHtml(r)}</div>
      </div>
    </header>
    ${r.why ? `<p class="why">${esc(r.why)}</p>` : ""}
    <div class="alerts">${alertsHtml(d)}<p class="alert daylight" hidden></p></div>
    <div class="actions">
      <button type="button" class="secondary" data-action="elevation">${t("Elevation profile")}</button>
      <a class="secondary" href="/api/routes/${encodeURIComponent(d.id)}/gpx" download>GPX</a>
      <button type="button" class="secondary" data-action="share">${t("Share")}</button>
      ${official}
    </div>
    <section class="hike-section">
      <h3>${t("Getting there")}</h3>
      ${state.travel === "car" ? carDirections(d) : `<p class="trip-when">${t("From {place} on {day}, leaving after", {
        place: `<b>${esc(state.origin || "Zürich")}</b>`, day: formatDay(state.day || nextSaturday()) })}
        <input class="leave" type="time" required value="${state.trips[d.id]?.time || state.leave || "08:00"}" aria-label="${t("Leave after")}"></p>
      <div class="trip"></div>`}
    </section>
    ${d.kind === "ski" ? avalancheHtml(d) : ""}
    <section class="hike-section">
      <h3>${state.day ? t("Weather on {day}", { day: formatDay(state.day) }) : t("Weather")}</h3>
      ${weather}
    </section>
    ${d.highlights.length ? `<details class="hike-section along">
      <summary><h3>${t("Along the way")}</h3></summary>
      <ul class="highlights">${d.highlights.map((h) => `<li>${esc(highlightText(h))}</li>`).join("")}</ul>
    </details>` : ""}`;
  view.querySelector('[data-action="elevation"]').addEventListener("click", () => showElevation(d));
  view.querySelector('[data-action="share"]').addEventListener("click", (e) => shareHike(d, e.currentTarget));
  // Where from and which day were asked on the home page: look the connections up right away.
  const leave = view.querySelector(".leave");
  if (!leave) return;
  const box = view.querySelector(".trip");
  const lookUp = () => findTrip(d, box, state.origin || "Zürich", state.day || nextSaturday(), leave.value || "08:00");
  leave.addEventListener("change", lookUp);
  if (state.trips[d.id]) renderTrip(d, box);
  else lookUp();
  mapSeason(); // its forecast moves the snow line
}

// ---------- ski tours: the bulletin, the steep sections, the slope colours ----------

const DANGER_NAMES = { 1: "low", 2: "moderate", 3: "considerable", 4: "high", 5: "very high" };
const PROBLEMS = {
  new_snow: "New snow", wind_slab: "Wind slab", persistent_weak_layers: "Persistent weak layers",
  wet_snow: "Wet snow", gliding_snow: "Gliding snow", no_distinct_avalanche_problem: "No distinct avalanche problem",
  favourable_situation: "Favourable situation",
};
// The SLF's classes, in the colours of swisstopo's slope layer (on the map too).
const SLOPE_CLASSES = { 1: ["30–35°", "#f2e50a"], 2: ["35–40°", "#f46f24"], 3: ["40–45°", "#de055b"], 4: ["45–50°", "#c889bb"], 5: ["> 50°", "#4b4b4b"] };
const SKI_LINE = "#1f5fbf";
const SLF_URL = { en: "https://www.slf.ch/en/avalanche-bulletin-and-snow-situation/", de: "https://www.slf.ch/de/lawinenbulletin-und-schneesituation/", fr: "https://www.slf.ch/fr/bulletin-davalanches-et-situation-nivologique/", it: "https://www.slf.ch/it/bollettino-valanghe-e-situazione-nivologica/" };

function avalancheHtml(d) {
  const b = d.avalanche;
  const until = b ? new Date(b.valid_to).toLocaleString(LOCALE, { weekday: "short", hour: "2-digit", minute: "2-digit" }) : "";
  const bulletin = b
    ? `<p class="danger-line"><span class="danger danger-${b.level}">${b.level}${esc(b.subdivision)}</span>
        <b>${t(DANGER_NAMES[b.level] || "no rating")}</b> · ${esc(b.region)} · ${t("valid until {t}", { t: esc(until) })}</p>
       <ul class="problems">${b.problems.map((p) => `<li><b>${t(PROBLEMS[p.kind] || p.kind)}</b>: ${problemWhere(p)}</li>`).join("")}</ul>`
    : `<p class="trip-note warn">${t("No avalanche bulletin covers this day yet: it comes out at 17:00 the day before.")}</p>`;
  const sections = (d.sections || []).map((s) => `<li class="${s.over_limit ? "over" : s.in_core ? "core" : ""}">
      <i class="swatch-slope" style="background:${SLOPE_CLASSES[s.steepest][1]}"></i>
      ${s.way === "down" ? `<span class="flag down">${t("down")}</span>` : ""} km ${s.from_km.toFixed(1)}–${s.to_km.toFixed(1)} · <b>${SLOPE_CLASSES[s.steepest][0]}</b> ${t(s.on_track ? "on the track" : "above the track")}
      ${s.aspect ? `· ${t("facing {a}", { a: t(s.aspect) })}` : ""} · ${s.min_alt_m}–${s.max_alt_m} m
      ${s.over_limit ? `<span class="flag over">${t("over the rule of thumb")}</span>` : s.in_core ? `<span class="flag core">${t("in the bulletin's aspects and heights")}</span>` : ""}
    </li>`).join("");
  return `<section class="hike-section avalanche">
      <h3>${t("Avalanches")}</h3>
      ${bulletin}
      <h4>${t(d.ski?.descent?.kind === "other_line" ? "Steep sections, up and down" : "Steep sections on the way up")}</h4>
      ${sections ? `<ul class="sections">${sections}</ul>` : `<p class="trip-note">${t("The way up stays on slopes under 30°.")}</p>`}
      <p class="trip-note">${t("Slopes from swisstopo's 10 m terrain model; where the track meets a cliff or a gully the model cannot tell the track from the slope. The rule of thumb: at moderate danger avoid slopes over 40° in the aspects and heights the bulletin names, at considerable over 35° there and over 40° anywhere, at high stay under 30°.")}</p>
      <p class="credit"><a href="${SLF_URL[LANG] || SLF_URL.en}" target="_blank" rel="noopener">${t("Avalanche bulletin: WSL Institute for Snow and Avalanche Research SLF ↗")}</a></p>
    </section>`;
}

function problemWhere(p) {
  const parts = [p.aspects.length ? p.aspects.map((a) => t(a)).join(", ") : t("all aspects")];
  if (p.lower_m != null) parts.push(t("above {m} m", { m: p.lower_m }));
  if (p.upper_m != null) parts.push(t("below {m} m", { m: p.upper_m }));
  if (p.period !== "all_day") parts.push(t(p.period === "later" ? "later in the day" : "earlier in the day"));
  return parts.join(", ");
}

// Warnings first: closed or diverted trails on the route, then snow, wind and rain.
function alertsHtml(d) {
  const closures = (d.closures || []).map((c) => `<details class="alert warn">
      <summary>${c.paths?.length ? `<i class="swatch ${c.kind}" title="${t("On the map")}"></i>` : ""}<b>${t(c.kind === "closure" ? "Trail closed" : "Diversion")}: ${esc(c.title)}</b> · ${esc(c.reason)}, ${esc(c.duration)}</summary>
      <p>${esc(c.details)}</p>
      ${/^https:\/\//.test(c.url || "") ? `<a href="${esc(c.url)}" target="_blank" rel="noopener">${t("More information ↗")}</a>` : ""}
    </details>`).join("");
  return closures + (d.alerts || []).map((a) => `<p class="alert ${a.level}">${esc(alertText(a))}</p>`).join("");
}

// Warnings arrive with their numbers, so they read in the visitor's language.
const ALERT_TEXTS = {
  deep_snow: "About {cm} cm of snow on the ground at the highest point ({top} m). Check that the trail is open in winter; you may need boots, poles or snowshoes.",
  some_snow: "A little snow at the highest point ({top} m, about {cm} cm): the trail may be icy in places.",
  fresh_snow: "Fresh snow possible above about {m} m.",
  gusts: "Strong gusts up to {kmh} km/h: take care on ridges and exposed sections.",
  wet: "Wet day: about {mm} mm of rain or snow expected.",
  alpine: "About {km} km of blue-white alpine trail: for experienced hikers only, with scrambling, exposed passages or glaciers possible.",
  season_snow: "This route reaches {top} m, where snow is likely at this time of year. Check that the trail is open before you go.",
  avalanche_none: "No avalanche bulletin covers this day yet (it comes out at 17:00 the day before). Read it on slf.ch before you go.",
  avalanche_level: "Avalanche danger {danger}{sub} ({name}) in {region}.",
  avalanche_no_tours: "Very high avalanche danger: no ski tours.",
  avalanche_over: "{n} steep section(s), up to {steepest}, are steeper than the usual rule of thumb for danger level {danger} allows.",
  avalanche_core: "{n} steep section(s) face the aspects and lie at the heights the bulletin warns about: within the rule of thumb, but judge them on the spot.",
  wildlife: "Crosses the wildlife rest area {name} ({period}): stay on the marked route.",
  no_refreeze: "No frost overnight at {m} m: the snow may be wet and weak from the morning on.",
  thaw: "Start at first light ({start}) and be off the steep slopes facing east, south and west by {thaw}: it is above 0 °C at {m} m from then.",
  thaw_later: "Above 0 °C at {m} m from about {thaw}: an early start (first light {start}) keeps you ahead of the softening snow.",
  dry_slab_all_day: "Today's problem is dry slabs: they are no safer early in the morning, so the time of day does not help with them.",
  ski_down_elsewhere: "The descent ({descent} m) ends at another place than the start and is not drawn here: read the SAC description and plan the way home from there.",
  ski_gear: "Carry an avalanche transceiver, a shovel and a probe, and know how to use them. This page is a planning aid: it cannot see the snow. Decide on the spot.",
};
function alertText(a) {
  const extra = a.kind === "avalanche_level" ? { name: t(DANGER_NAMES[a.danger] || "no rating") } : {};
  return ALERT_TEXTS[a.kind] ? t(ALERT_TEXTS[a.kind], { ...a, top: a.top_m, ...extra }) : a.text;
}

function weatherText(f) {
  const cap = (x) => x.charAt(0).toUpperCase() + x.slice(1);
  return [
    t("Sunrise {a}, sunset {b}.", { a: f.sunrise.slice(11, 16), b: f.sunset.slice(11, 16) }),
    cap(f.conditions.map((c) => t(c)).join(", ")) + "; " + [
      t("{min} to {max} °C", { min: Math.round(f.min_temp_c), max: Math.round(f.max_temp_c) }),
      t("precipitation chance up to {p}%", { p: f.max_rain_chance_pct }),
      t("{mm} mm precipitation", { mm: f.total_precipitation_mm.toFixed(1) }),
      t("gusts up to {g} km/h", { g: Math.round(f.max_gusts_kmh) }),
    ].join(", ") + ".",
    cap(t("snow on the ground about {cm} cm", { cm: f.snow_depth_cm })) + ", " +
      t("freezing level down to {m} m", { m: f.min_freezing_level_m }) + ".",
    t("Forecast for {m} m.", { m: Math.round(f.elevation_m) }),
  ].join(" ");
}

// "Villages and hamlets: Eggrüti, Feldbach": translate the label, keep the names.
function highlightText(h) {
  const cut = h.indexOf(": ");
  return cut < 0 ? h : `${t(h.slice(0, cut))}: ${h.slice(cut + 2)}`;
}

// Daylight: when would the hiker finish with the train they picked, compared with sunset?
const DAYLIGHT_MARGIN_MIN = 45;
function updateDaylight(d, data, conn) {
  const box = $("hike-view").querySelector(".daylight");
  if (!box) return;
  const sunset = d.forecast?.sunset?.slice(11, 16);
  if (!conn || !sunset) { box.hidden = true; return; }
  const finish = new Date(new Date(conn.arrival).getTime() + ((data.start_stop.walk_min || 0) + data.hike_min) * 60000);
  const minutes = (hm) => +hm.slice(0, 2) * 60 + +hm.slice(3, 5);
  const left = minutes(sunset) - minutes(hhmm(finish.toISOString()));
  box.hidden = left > DAYLIGHT_MARGIN_MIN;
  box.className = `alert daylight ${left < 0 ? "warn" : "info"}`;
  box.textContent = left < 0
    ? t("With this train you'd finish around {t}, after sunset ({s}). Take an earlier one, or bring a headlamp.", { t: hhmm(finish.toISOString()), s: sunset })
    : t("With this train you'd finish around {t}, only {m} min before sunset ({s}).", { t: hhmm(finish.toISOString()), m: left, s: sunset });
}

// By car: a directions link to the start, and a warning if the hike ends elsewhere.
function carDirections(d) {
  const start = d.profile[0], end = d.profile.at(-1);
  const apart = distanceKm(start[2], start[3], end[2], end[3]);
  const url = "https://www.google.com/maps/dir/?api=1&travelmode=driving" +
    `&origin=${encodeURIComponent(state.origin || "")}&destination=${start[2]},${start[3]}`;
  return `<p class="trip-note">${d.start_stop ? t("Park near the start (by {stop}).", { stop: esc(d.start_stop.name) }) : t("Park near the start.")}</p>
    ${apart > 0.5 ? `<p class="trip-note warn">${t("This hike ends {km} km from where it starts: you'd need a bus or train back to the car.", { km: apart.toFixed(1) })}</p>` : ""}
    <div class="actions"><a href="${url}" target="_blank" rel="noopener">${t("Directions to the start")}</a></div>`;
}

function distanceKm(lat1, lon1, lat2, lon2) {
  const r = Math.PI / 180, x = (lon2 - lon1) * r * Math.cos((lat1 + lat2) / 2 * r), y = (lat2 - lat1) * r;
  return Math.hypot(x, y) * 6371;
}

// ---------- route on the map ----------

// Fit the map to `bounds`, leaving room at the bottom when the elevation panel is open.
function fit(bounds, maxZoom = 14) {
  const panel = $("elevation");
  const bottom = panel.hidden ? 40 : panel.offsetHeight + 50;
  map.fitBounds(bounds, { paddingTopLeft: [40, 40], paddingBottomRight: [40, bottom], maxZoom });
}

// The hike only: the trains stay drawn, but the view keeps to the hike; zooming out is up to the user.
function routeBounds() {
  const bounds = L.latLngBounds([]);
  routeLayer.eachLayer((layer) => layer.getBounds && bounds.extend(layer.getBounds()));
  return bounds;
}

function drawRoute(d) {
  routeLayer.clearLayers();
  const latlngs = d.profile.map((p) => [p[2], p[3]]);
  ibex.avoid = latlngs.filter((_, i) => i % 5 === 0); // every ~100 m is close enough
  const ski = d.kind === "ski";
  // White casing so the line reads on top of the busy national map.
  L.polyline(latlngs, { color: "#fff", weight: 9, opacity: 0.9 }).addTo(routeLayer);
  const descent = ski ? d.ski.descent : null;
  const downAt = descent?.kind === "other_line" ? d.profile.findIndex((p) => p[0] > descent.from_km) : -1;
  const up = downAt > 0 ? latlngs.slice(0, downAt) : latlngs;
  const line = L.polyline(up, { color: ski ? SKI_LINE : COLORS.hike, weight: 5 })
    .bindTooltip(t("Click for the elevation profile"), { sticky: true })
    .on("click", () => showElevation(d))
    .addTo(routeLayer);
  if (downAt > 0) { // a traverse: the way down, dashed, to another place
    L.polyline(latlngs.slice(downAt - 1), { color: SKI_LINE, weight: 5, dashArray: "2 9" })
      .bindTooltip(t("The way down"), { sticky: true })
      .on("click", () => showElevation(d))
      .addTo(routeLayer);
  }
  if (ski) {
    drawSlopeRuns(d);
    // The steep slopes around the tour, as the SLF classes them; and where wildlife rests.
    OVERLAYS.slopes.addTo(map);
    OVERLAYS.wildlife.addTo(map);
  }
  const markers = [[latlngs[0], `${t("Start")} · ${esc(d.start_stop?.name ?? "")}`]];
  if (!ski || downAt > 0) markers.push([latlngs.at(-1), `${t("End")} · ${esc(d.end_stop?.name ?? "")}`]);
  for (const [latlng, label] of markers) {
    L.circleMarker(latlng, { radius: 7, color: "#fff", weight: 2, fillColor: COLORS.hike, fillOpacity: 1 })
      .bindTooltip(label).addTo(routeLayer);
  }
  drawClosures(d);
  fit(line.getBounds());
}

// The stretches of a ski tour on 30° and more, in the class colours, over the blue line.
function drawSlopeRuns(d) {
  let run = [];
  const flush = (cls) => {
    if (run.length > 1) {
      L.polyline(run, { color: SLOPE_CLASSES[cls][1], weight: 5, opacity: 1 })
        .bindTooltip(`${SLOPE_CLASSES[cls][0]} · ${t("Click for the elevation profile")}`, { sticky: true })
        .on("click", () => showElevation(d)).addTo(routeLayer);
    }
    run = [];
  };
  let current = 0;
  for (const p of d.profile) {
    const cls = p[4] || 0;
    if (cls !== current) {
      if (current) { run.push([p[2], p[3]]); flush(current); }
      current = cls;
      if (cls) run = [[p[2], p[3]]];
    } else if (cls) {
      run.push([p[2], p[3]]);
    }
  }
  if (current) flush(current);
}

// Closed sections (red) and the signposted ways around them (orange), with what and why
// on hover. Drawn over the hike: a closure is often on the hike itself.
const CLOSURE_COLORS = { closure: "#b3001b", diversion: "#ef7d00" };
function drawClosures(d) {
  closureLayer.clearLayers();
  for (const c of d.closures || []) {
    const tip = `<b>${t(c.kind === "closure" ? "Trail closed" : "Diversion")}: ${esc(c.title)}</b><br>` +
      `${esc(c.reason)} · ${esc(c.duration)}` + (c.kind === "diversion" ? `<br>${t("Follow the signposted diversion.")}` : "");
    for (const path of c.paths || []) {
      if (path.length < 2) continue;
      L.polyline(path, { color: "#fff", weight: 8, opacity: 0.9 }).addTo(closureLayer);
      L.polyline(path, { color: CLOSURE_COLORS[c.kind], weight: 5, dashArray: "6 6" })
        .bindTooltip(tip, { sticky: true, className: "stop-tip" }).addTo(closureLayer);
    }
  }
}

// ---------- elevation profile ----------

$("elevation-close").addEventListener("click", hideElevation);

function hideElevation() {
  if ($("elevation").hidden) return;
  $("elevation").hidden = true;
  if (routeLayer.getLayers().length) fit(routeBounds());
  if (cursor) { cursor.remove(); cursor = null; }
}

function showElevation(d) {
  $("elevation").hidden = false;
  $("elevation-title").textContent = d.kind === "ski"
    ? `${d.title} · ${d.ski.grade} · +${d.ascent_m} m · ↑ ${duration(d.ski.ascent_min)}`
    : `${d.title} · ${d.distance_km} km · +${d.ascent_m} m / −${d.descent_m} m · ${duration(d.hiking_time_min)}`;
  drawChart(d.profile);
  fit(routeBounds());
}

function drawChart(profile) {
  const box = $("elevation-chart");
  const w = box.clientWidth, h = box.clientHeight;
  const pad = { l: 44, r: 10, t: 14, b: 20 };
  const dMax = profile.at(-1)[0];
  const alts = profile.map((p) => p[1]);
  let aMin = Math.min(...alts), aMax = Math.max(...alts);
  const span = Math.max(aMax - aMin, 100);
  aMin = Math.floor((aMin - span * 0.1) / 50) * 50;
  aMax = Math.ceil((aMax + span * 0.1) / 50) * 50;
  const x = (dist) => pad.l + (dist / dMax) * (w - pad.l - pad.r);
  const y = (alt) => pad.t + ((aMax - alt) / (aMax - aMin)) * (h - pad.t - pad.b);

  const line = profile.map((p, i) => `${i ? "L" : "M"}${x(p[0]).toFixed(1)},${y(p[1]).toFixed(1)}`).join("");
  const area = `${line}L${x(dMax)},${h - pad.b}L${x(0)},${h - pad.b}Z`;
  const altStep = niceStep((aMax - aMin) / 3);
  const kmStep = niceStep(dMax / 6);
  let grid = "";
  for (let a = Math.ceil(aMin / altStep) * altStep; a <= aMax; a += altStep) {
    grid += `<line class="chart-grid" x1="${pad.l}" x2="${w - pad.r}" y1="${y(a)}" y2="${y(a)}"/>` +
      `<text class="chart-label" x="${pad.l - 6}" y="${y(a) + 3}" text-anchor="end">${a} m</text>`;
  }
  for (let k = 0; k <= dMax + 1e-9; k += kmStep) {
    grid += `<text class="chart-label" x="${x(k)}" y="${h - 5}" text-anchor="middle">${+k.toFixed(1)} km</text>`;
  }
  // A ski tour: the steepness along the way, as a band of the slope colours at the bottom.
  let band = "";
  for (let i = 0; i < profile.length - 1; i++) {
    const cls = profile[i][4];
    if (cls) band += `<rect x="${x(profile[i][0]).toFixed(1)}" y="${h - pad.b - 6}" width="${Math.max(1, x(profile[i + 1][0]) - x(profile[i][0])).toFixed(1)}" height="6" fill="${SLOPE_CLASSES[cls][1]}"/>`;
  }
  box.innerHTML = `<svg viewBox="0 0 ${w} ${h}" role="img" aria-label="${t("Elevation profile")}">
    ${grid}<path class="chart-area" d="${area}"/><path class="chart-line" d="${line}"/>${band}
    <g class="hover" visibility="hidden"><line class="chart-cursor" y1="${pad.t}" y2="${h - pad.b}"/>
    <circle r="4" fill="${COLORS.hike}" stroke="#fff" stroke-width="2"/><text class="chart-tip" y="${pad.t - 2}"/></g>
    <rect x="${pad.l}" y="0" width="${w - pad.l - pad.r}" height="${h}" fill="transparent"/></svg>`;

  // Hovering the chart moves a marker along the route on the map.
  const svg = box.querySelector("svg");
  const hover = svg.querySelector(".hover");
  const move = (clientX) => {
    const rect = svg.getBoundingClientRect();
    const dist = ((clientX - rect.left - pad.l) / (w - pad.l - pad.r)) * dMax;
    let i = 0;
    while (i < profile.length - 1 && profile[i + 1][0] < dist) i++;
    const p = profile[i];
    hover.setAttribute("visibility", "visible");
    hover.querySelector("line").setAttribute("x1", x(p[0]));
    hover.querySelector("line").setAttribute("x2", x(p[0]));
    hover.querySelector("circle").setAttribute("cx", x(p[0]));
    hover.querySelector("circle").setAttribute("cy", y(p[1]));
    const tip = hover.querySelector("text");
    tip.textContent = `${p[0].toFixed(1)} km · ${p[1]} m` + (p[4] ? ` · ${SLOPE_CLASSES[p[4]][0]}` : "");
    tip.setAttribute("x", Math.min(Math.max(x(p[0]), pad.l + 40), w - 50));
    tip.setAttribute("text-anchor", "middle");
    if (!cursor) cursor = L.circleMarker([p[2], p[3]], { radius: 7, color: "#fff", weight: 3, fillColor: "#1f2421", fillOpacity: 1 }).addTo(map);
    cursor.setLatLng([p[2], p[3]]);
  };
  svg.addEventListener("mousemove", (e) => move(e.clientX));
  svg.addEventListener("touchmove", (e) => { move(e.touches[0].clientX); e.preventDefault(); }, { passive: false });
  svg.addEventListener("mouseleave", () => {
    hover.setAttribute("visibility", "hidden");
    if (cursor) { cursor.remove(); cursor = null; }
  });
}

function niceStep(raw) {
  const pow = 10 ** Math.floor(Math.log10(raw));
  return [1, 2, 5, 10].map((m) => m * pow).find((s) => s >= raw) || pow * 10;
}

// ---------- public transport ----------

async function findTrip(d, box, origin, day, time) {
  box.innerHTML = `<p class="trip-note">${t("Looking up connections…")}</p>`;
  const params = new URLSearchParams({ route_id: d.id, origin, day, depart_after: time });
  const response = await fetch(`/api/trip?${params}`);
  if (state.selected !== d.id) return; // the user opened another card meanwhile
  if (!response.ok) { box.innerHTML = `<p class="error">${t("No connections found from {place}. Try another starting place on the home page.", { place: esc(origin) })}</p>`; return; }
  state.trips[d.id] = { data: await response.json(), out: 0, back: 0, dir: "out", time };
  renderTrip(d, box);
}

// One direction at a time: the way there, or the way back after the hike.
function renderTrip(d, box) {
  const trip = state.trips[d.id];
  const { data } = trip;
  if (!data.outbound.length) {
    box.innerHTML = `<p class="trip-note">${t("No connections to {stop}. Check the place name.", { stop: esc(data.start_stop.name) })}</p>`;
    tripLayer.clearLayers();
    return;
  }
  const back = trip.dir === "back";
  const conns = back ? data.return : data.outbound;
  const which = back ? "back" : "out";
  const home = state.origin || "Zürich";
  const tab = (dir, label, route) => `<button type="button" class="dir-tab ${trip.dir === dir ? "on" : ""}" data-dir="${dir}" aria-pressed="${trip.dir === dir}">
      <b>${label}</b><span>${route}</span></button>`;
  const note = back
    ? t("Finish around {t} ({d} with breaks).", { t: `<b>${hhmm(data.expected_finish)}</b>`, d: duration(data.hike_min) }) +
      (data.end_stop.walk_min ? " " + t("Then a {d} walk to the stop.", { d: duration(data.end_stop.walk_min) }) : "")
    : data.start_stop.walk_min ? t("Then a {d} walk to the start of the hike.", { d: duration(data.start_stop.walk_min) })
    : t("The hike starts at the stop.");
  box.innerHTML = `
    <div class="dir-tabs" role="group" aria-label="${t("Direction")}">
      ${tab("out", t("There"), `${esc(home)} → ${esc(data.start_stop.name)}`)}
      ${tab("back", t("Back"), `${esc(data.end_stop.name)} → ${esc(home)}`)}
    </div>
    <p class="trip-note">${note}</p>
    ${conns.length ? `<ul class="conns">${conns.map((c, i) => `
      <li><button type="button" class="conn ${trip[which] === i ? "active" : ""}" data-i="${i}">
        <span class="conn-head"><b>${hhmm(c.departure)} → ${hhmm(c.arrival)}</b>
          <span class="conn-meta">${t("{n} min", { n: c.duration_min })} · ${changes(c.transfers)}</span></span>
        <span class="conn-meta">${c.legs.filter((l) => l.line !== "walk").map((l) => `<span class="badge ${mode(l.line)}">${esc(l.line)}</span>`).join(" ")}</span>
        <span class="conn-legs">${c.legs.map(legHtml).join("")}</span>
      </button></li>`).join("")}</ul>` : `<p class="trip-note">${t("No connections back found.")}</p>`}
    ${sbbHtml(conns[trip[which]])}
    ${keyHtml(conns[trip[which]])}`;
  box.querySelectorAll(".dir-tab").forEach((button) =>
    button.addEventListener("click", () => { trip.dir = button.dataset.dir; renderTrip(d, box); }));
  box.querySelectorAll(".conn").forEach((button) =>
    button.addEventListener("click", () => { trip[which] = +button.dataset.i; renderTrip(d, box); }));
  drawTrip(conns[trip[which]], back, data);
  updateDaylight(d, data, data.outbound[trip.out]);
}

// The picked connection on sbb.ch, to check it and buy the ticket (SBB's deep link format).
function sbbHtml(c) {
  if (!c?.from?.id || !c?.to?.id) return "";
  // sbb.ch's own format, as its timetable writes it: stops=Zürich+HB_I8503000~Bern_I8507000,
  // date="2026-12-19" (quoted), time=08_07, moment=dep.
  const stop = (st) => `${encodeURIComponent(st.name).replace(/%20/g, "+")}_I${st.id}`;
  const url = `https://www.sbb.ch/${LANG}?stops=${stop(c.from)}~${stop(c.to)}` +
    `&date=${encodeURIComponent(`"${c.departure.slice(0, 10)}"`)}&time=${hhmm(c.departure).replace(":", "_")}&moment=dep`;
  return `<p class="sbb"><a href="${esc(url)}" target="_blank" rel="noopener">${t("Tickets for the {t} on sbb.ch ↗", { t: hhmm(c.departure) })}</a></p>`;
}

// The map's key, for this connection only: the colours it uses, in the order they appear.
const KEY_NAMES = { hike: "Hike", train: "Train", bus: "Bus, boat", cable: "Cable car", walk: "Walk" };
function keyHtml(c) {
  if (!c) return "";
  const kinds = ["hike", ...new Set(c.legs.map((l) => mode(l.line)))];
  return `<p class="map-key">${kinds.map((k) => `<span><i class="swatch ${k}"></i>${t(KEY_NAMES[k])}</span>`).join("")}</p>`;
}

function legHtml(l) {
  return `<span class="leg"><span>${hhmm(l.departure)}</span><span class="badge ${mode(l.line)}">${esc(l.line)}</span><span>${esc(l.from_stop)} → ${esc(l.to_stop)} ${hhmm(l.arrival)}</span></span>`;
}

function drawTrip(c, back, data) {
  tripLayer.clearLayers();
  drawConnection(c, back);
  // The walk between the stop and the hike, along the trails.
  const [stop, text] = back ? [data.end_stop, "{d} walk from the end of the hike"] : [data.start_stop, "{d} walk to the start of the hike"];
  if (stop.path?.length >= 2) {
    tripLayer.addLayer(L.polyline(stop.path, { color: COLORS.hike, weight: 3, opacity: 0.8, dashArray: "2 7" })
      .bindTooltip(esc(t(text, { d: duration(stop.walk_min) })), { sticky: true }));
  }
  stopMarkers([{ c, back }], data);
  animateTrip(c);
  if (c) showMapHint();
}

// A point that rides the connection on the map, on the timetable's clock sped up: steady
// along each leg from its departure to its arrival, waiting at a change for as long as the
// change takes. Loops until another trip is drawn. None for people who prefer less motion.
let tripRun = 0;
function animateTrip(c) {
  const run = ++tripRun;
  if (!c || matchMedia("(prefers-reduced-motion: reduce)").matches) return;
  const time = (s) => (s ? Date.parse(s) : NaN);
  const legs = c.legs.filter((l) => l.path.length >= 2).map((l) => {
    const pts = l.path.map((p) => L.latLng(p));
    const cum = [0];
    for (let i = 1; i < pts.length; i++) cum.push(cum[i - 1] + pts[i].distanceTo(pts[i - 1]));
    return { pts, cum, kind: mode(l.line), dep: time(l.departure), arr: time(l.arrival) };
  });
  // A walk between stops may come without times: it fills the gap between its neighbours.
  legs.forEach((l, i) => {
    if (Number.isNaN(l.dep)) l.dep = legs[i - 1]?.arr ?? legs[i + 1]?.dep;
    if (Number.isNaN(l.arr)) l.arr = legs[i + 1]?.dep ?? l.dep;
  });
  const timed = legs.filter((l) => Number.isFinite(l.dep) && Number.isFinite(l.arr) && l.arr >= l.dep);
  if (!timed.length) return;
  const start = timed[0].dep, end = timed.at(-1).arr;
  const minutes = Math.max(1, (end - start) / 60000);
  const playMs = Math.min(20000, Math.max(8000, minutes * 150)), pauseMs = 1500;

  const dot = L.circleMarker(timed[0].pts[0], {
    radius: 7, weight: 3, color: "#fff", fillColor: COLORS[timed[0].kind], fillOpacity: 1,
    interactive: false,
  });
  tripLayer.addLayer(dot);
  const at = (leg, f) => {
    const d = f * leg.cum.at(-1);
    let i = 1;
    while (i < leg.cum.length - 1 && leg.cum[i] < d) i++;
    const span = leg.cum[i] - leg.cum[i - 1] || 1;
    const k = (d - leg.cum[i - 1]) / span, a = leg.pts[i - 1], b = leg.pts[i];
    return L.latLng(a.lat + (b.lat - a.lat) * k, a.lng + (b.lng - a.lng) * k);
  };
  let t0 = null;
  const frame = (now) => {
    if (run !== tripRun || !tripLayer.hasLayer(dot)) return;
    t0 ??= now;
    const clock = start + (Math.min(now - t0, playMs) / playMs) * (end - start);
    // The leg under way, or the one just finished while waiting for the next.
    let leg = timed[0], f = 0;
    for (const l of timed) {
      if (clock < l.dep) break;
      leg = l;
      f = l.arr > l.dep ? Math.min(1, (clock - l.dep) / (l.arr - l.dep)) : 1;
    }
    dot.setLatLng(at(leg, f));
    dot.setStyle({ fillColor: COLORS[leg.kind] });
    if (now - t0 >= playMs + pauseMs) t0 = now;  // round again
    requestAnimationFrame(frame);
  };
  requestAnimationFrame(frame);
}

// Arrows show the direction; walks between stops are dotted.
function drawConnection(c, back) {
  if (!c) return;
  for (const leg of c.legs.filter((l) => l.path.length >= 2)) {
    const kind = mode(leg.line);
    const color = COLORS[kind];
    const ride = kind === "walk" ? t("Walk") : leg.line;
    const tip = esc(`${t(back ? "Back" : "There")} · ${ride} ${hhmm(leg.departure)} ${leg.from_stop} → ${hhmm(leg.arrival)} ${leg.to_stop}`);
    tripLayer.addLayer(L.polyline(leg.path, {
      color, weight: kind === "walk" ? 3 : 4, opacity: 0.95, dashArray: kind === "walk" ? "4 6" : null,
    }).bindTooltip(tip, { sticky: true }));
    if (kind !== "walk") addArrows(leg.path, color);
  }
}

// Shown the first time a trip is drawn, then never again in this browser.
function showMapHint() {
  try { if (localStorage.getItem("hintSeen")) return; localStorage.setItem("hintSeen", "1"); } catch { /* show it anyway */ }
  const hint = $("map-hint");
  hint.hidden = false;
  setTimeout(() => { hint.hidden = true; }, 6000);
}

// One marker per stop where something happens: where to board, change and get off,
// with the time, the line and its direction, and the platform.
function stopMarkers(trips, data) {
  const finish = data.expected_finish;
  const stops = new Map();
  const add = (name, latlng, line, text) => {
    if (!stops.has(name)) stops.set(name, { latlng, line, notes: [] });
    stops.get(name).notes.push(text);
  };
  const platform = (p) => (p ? t(", platform {p}", { p: esc(p) }) : "");
  const board = (leg) => t("{t} board {line}", { t: `<b>${hhmm(leg.departure)}</b>`, line: esc(leg.line) }) +
    (leg.towards ? t(" towards {dest}", { dest: esc(leg.towards) }) : "") + platform(leg.from_platform);
  for (const { c, back } of trips) {
    if (!c) continue;
    const way = t(back ? "Back" : "There");
    const rides = c.legs.filter((l) => l.line !== "walk" && l.path.length >= 2);
    rides.forEach((leg, i) => {
      const prev = rides[i - 1], next = rides[i + 1];
      if (prev && prev.to_stop === leg.from_stop) {
        add(leg.from_stop, leg.path[0], leg.line, `${way}: ${t("change: arrive {t} ({line})", { t: hhmm(prev.arrival), line: esc(prev.line) })}` +
          `${platform(prev.to_platform)}${t(", then ")}${board(leg)}`);
      } else {
        const first = i === 0
          ? (back ? `${t("hike ends around {t}", { t: hhmm(finish) })}${data.end_stop.walk_min ? t(", {d} walk here", { d: duration(data.end_stop.walk_min) }) : ""}, ` : `${t("start")}, `)
          : "";
        add(leg.from_stop, leg.path[0], leg.line, `${way}: ${first}${board(leg)}`);
      }
      if (!next || next.from_stop !== leg.to_stop) {
        const then = !next
          ? (back ? t(", you're back") : ", " + (data.start_stop.walk_min ? t("{d} walk to the start of the hike", { d: duration(data.start_stop.walk_min) }) : t("start walking")))
          : ", " + t("walk to {stop}", { stop: esc(next.from_stop) });
        add(leg.to_stop, leg.path.at(-1), leg.line,
          `${way}: <b>${hhmm(leg.arrival)}</b> ${t("get off")}${platform(leg.to_platform)}${then}`);
      }
    });
  }
  for (const [name, stop] of stops) {
    tripLayer.addLayer(L.marker(stop.latlng, {
      icon: L.divIcon({
        className: "", iconSize: [24, 24],
        html: `<span class="stop-pulse ${mode(stop.line)}"></span>`,
      }),
      title: name,
    }).bindTooltip(`<b>${esc(name)}</b><br>${stop.notes.join("<br>")}`, {
      direction: "top", offset: [0, -12], className: "stop-tip",
    }));
  }
}

// Arrowheads spread along a leg, about one per 10 km (at least one, at most eight).
// Angles are taken in map pixels, which keep their direction at every zoom.
function addArrows(path, color) {
  const pts = path.map((p) => map.project(L.latLng(p), 12));
  const cum = [0];
  for (let i = 1; i < pts.length; i++) cum.push(cum[i - 1] + pts[i].distanceTo(pts[i - 1]));
  const total = cum.at(-1);
  if (!total) return;
  const count = Math.min(8, Math.max(1, Math.round(total / 400)));
  for (let k = 0; k < count; k++) {
    const target = (total * (k + 0.5)) / count;
    let i = 1;
    while (i < cum.length - 1 && cum[i] < target) i++;
    const a = pts[i - 1], b = pts[i];
    const f = (target - cum[i - 1]) / (cum[i] - cum[i - 1] || 1);
    const at = map.unproject(L.point(a.x + (b.x - a.x) * f, a.y + (b.y - a.y) * f), 12);
    const angle = (Math.atan2(b.y - a.y, b.x - a.x) * 180) / Math.PI;
    tripLayer.addLayer(L.marker(at, {
      interactive: false, keyboard: false,
      icon: L.divIcon({
        className: "", iconSize: [14, 14],
        html: `<div class="trip-arrow" style="transform: rotate(${angle.toFixed(1)}deg)"><i style="background: ${color}"></i></div>`,
      }),
    }));
  }
}

// ---------- sharing a hike ----------

// A link that opens this hike, from the same place, on the same day and train time,
// without asking the model: #hike=<id>&from=…&day=…&by=transit&at=08:00
async function shareHike(d, button) {
  const params = new URLSearchParams({
    hike: d.id, from: state.origin || "", day: state.day || "", by: state.travel,
    at: $("hike-view").querySelector(".leave")?.value || "08:00",
  });
  const url = `${location.origin}/#${params}`;
  try {
    if (navigator.share && matchMedia("(pointer: coarse)").matches) {
      await navigator.share({ title: d.title, text: `${d.title} · hikerli.ch`, url });
      return;
    }
    await navigator.clipboard.writeText(url);
    button.textContent = t("Link copied ✓");
  } catch {
    prompt(t("Copy this link:"), url);
    return;
  }
  setTimeout(() => { button.textContent = t("Share"); }, 2500);
}

async function openShared(params) {
  const id = params.get("hike");
  const day = /^\d{4}-\d{2}-\d{2}$/.test(params.get("day") || "") ? params.get("day") : nextSaturday();
  const travel = params.get("by") === "car" ? "car" : "transit";
  const from = (params.get("from") || "Zürich").slice(0, 60);
  document.body.classList.replace("landing", "explore");
  setTimeout(() => map.invalidateSize(), 50);
  resetResults();
  setStatus(t("Loading the shared hike"), true);
  const response = await fetch(`/api/routes/${encodeURIComponent(id)}?day=${day}&lang=${LANG}`);
  if (!response.ok) { showError(t("This shared hike could not be found.")); return; }
  const d = await response.json();
  $("from").value = from;
  $("day").value = day;
  document.querySelector(`input[name="travel"][value="${travel}"]`).checked = true;
  Object.assign(state, {
    routes: [d], picked: true, origin: from, day, travel, details: { [id]: d },
    leave: /^\d{2}:\d{2}$/.test(params.get("at") || "") ? params.get("at") : "08:00",
    form: { ...readForm(), question: "", level: "", hours: "any" }, // the sender's filters are unknown
    tabs: [id], view: id, // straight to the hike's tab, zoomed on it
  });
  renderSummary();
  setStatus(t("A hike shared with you. Change the search to find others."), false);
  history.replaceState(null, "", location.pathname); // a reload starts fresh
  renderCards();
}

// ---------- feedback: 👍 / 👎 on an answer, recorded with its trace in Langfuse ----------

function askFeedback(token) {
  const form = $("feedback");
  form.dataset.token = token || "";
  form.hidden = !token;
  form.querySelector(".feedback-ask").hidden = false;
  form.querySelector(".feedback-more").hidden = true;
  form.querySelector(".feedback-thanks").hidden = true;
  $("feedback-comment").value = "";
}

async function sendFeedback(helpful, comment = "") {
  const form = $("feedback");
  form.querySelector(".feedback-ask").hidden = true;
  form.querySelector(".feedback-more").hidden = true;
  form.querySelector(".feedback-thanks").hidden = false;
  try {
    await fetch("/api/feedback", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ token: form.dataset.token, helpful, comment }),
    });
  } catch { /* a lost rating is not worth an error message */ }
}

$("feedback").querySelectorAll(".vote").forEach((button) => button.addEventListener("click", () => {
  if (button.dataset.helpful === "1") return sendFeedback(true);
  // Not useful: ask what was wrong, which says far more than the vote.
  $("feedback").querySelector(".feedback-ask").hidden = true;
  $("feedback").querySelector(".feedback-more").hidden = false;
  $("feedback-comment").focus();
}));
$("feedback").addEventListener("submit", (e) => {
  e.preventDefault();
  sendFeedback(false, $("feedback-comment").value.trim());
});

// ---------- history ----------

// Past searches live in this browser only (localStorage): no account, nothing more on the
// server. Opening one shows its hikes again without asking the model, so it costs no question.
const HISTORY_KEY = "hikerli.searches";
const HISTORY_MAX = 20;
const FIELDS = ["from", "reach", "canton", "day", "question"];
const CHOICES = ["activity", "travel", "level", "hours"];

function readForm() {
  const form = {};
  for (const id of FIELDS) form[id] = $(id).value;
  for (const name of CHOICES) form[name] = picked(name);
  return form;
}

function fillForm(form) {
  for (const id of FIELDS) if (form[id] !== undefined) $(id).value = form[id];
  for (const name of CHOICES) {
    // Searches saved before ski tours existed were hikes.
    const value = name === "activity" ? form[name] || "hike" : form[name] || "";
    const input = document.querySelector(`input[name="${name}"][value="${CSS.escape(value)}"]`);
    if (input) input.checked = true;
  }
  showActivity();
}

function loadSearches() {
  try { return JSON.parse(localStorage.getItem(HISTORY_KEY)) || []; } catch { return []; }
}

function storeSearches(list) {
  try { localStorage.setItem(HISTORY_KEY, JSON.stringify(list.slice(0, HISTORY_MAX))); } catch { /* private window: no history */ }
  renderHistory();
}

function saveSearch(answer) {
  const entry = {
    id: Date.now().toString(36), at: new Date().toISOString(), form: state.form,
    travel: state.travel, origin: state.origin, day: state.day, routes: state.routes, answer,
    question: state.question,
  };
  state.current = entry.id;
  storeSearches([entry, ...loadSearches()]);
}

function openSearch(entry) {
  fillForm(entry.form);
  document.body.classList.replace("landing", "explore");
  setTimeout(() => map.invalidateSize(), 50);
  resetResults();
  Object.assign(state, {
    travel: entry.travel, origin: entry.origin, day: entry.day, routes: entry.routes,
    picked: true, form: entry.form, current: entry.id, question: entry.question || null,
  });
  document.body.classList.remove("editing");
  renderSummary();
  renderCards();
  setStatus(entry.answer, false);
  $("refine").hidden = !entry.question;
  renderHistory();
  document.body.classList.remove("history-shown"); // small screens: back to the results
}

const LEVELS = { easy: "Easy", medium: "Medium", hard: "Hard" };
const HOURS = { short: "under 2 h", half: "2–4 h", long: "4–6 h", any: "" };
const levelName = (level) => (LEVELS[level] ? t(LEVELS[level]) : "");
const hoursName = (hours) => (HOURS[hours] ? t(HOURS[hours]) : "");
function renderHistory() {
  const list = loadSearches();
  $("history").hidden = !list.length;
  $("history-open").hidden = !list.length;
  document.body.classList.toggle("has-history", list.length > 0);
  $("history-list").innerHTML = list.map((e) => {
    const f = e.form || {};
    const ski = f.activity === "ski";
    const title = f.question?.trim() || [ski ? t("Ski tour") : "", levelName(f.level), ski ? "" : hoursName(f.hours)].filter(Boolean).join(" · ");
    const count = e.routes.length;
    const found = ski ? (count === 1 ? t("1 ski tour") : t("{n} ski tours", { n: count })) : count === 1 ? t("1 hike") : t("{n} hikes", { n: count });
    const short = shortDay(e.day);
    return `<li><button type="button" class="history-item ${e.id === state.current ? "on" : ""}" data-id="${esc(e.id)}">
      <span class="history-title">${esc(title)}</span>
      <span class="history-meta">${t(f.travel === "car" ? "By car from {place}" : "From {place}", { place: esc(e.origin || "") })} · ${esc(short)} · ${found}</span>
    </button></li>`;
  }).join("");
  $("history-list").querySelectorAll(".history-item").forEach((button) =>
    button.addEventListener("click", () => {
      const entry = loadSearches().find((e) => e.id === button.dataset.id);
      if (entry) openSearch(entry);
    }));
}

$("history-clear").addEventListener("click", () => {
  try { localStorage.removeItem(HISTORY_KEY); } catch { /* nothing stored */ }
  state.current = null;
  renderHistory();
  document.body.classList.remove("history-shown");
});
$("history-open").addEventListener("click", () => document.body.classList.add("history-shown"));
$("history-close").addEventListener("click", () => document.body.classList.remove("history-shown"));
renderHistory();

// ---------- demo ----------

// /#demo replays a recorded agent run (static/demo.json): no API key, no cost.
if (location.hash === "#demo") playDemo();
else if (location.hash.startsWith("#hike=")) openShared(new URLSearchParams(location.hash.slice(1)));

async function playDemo() {
  const demo = await (await fetch("/static/demo.json")).json();
  $("question").value = demo.question;
  state.form = readForm();
  state.demo = true; // a replay: not saved in your searches
  renderSummary();
  document.body.classList.replace("landing", "explore");
  setTimeout(() => map.invalidateSize(), 50);
  resetResults();
  setStatus(t("Reading your request (recorded demo)"), true);
  for (const { event, data } of demo.events) {
    await new Promise((r) => setTimeout(r, 400));
    handleEvent(event, data);
  }
  // Then walk through the clicks: first card, elevation profile, trains from the origin.
  const first = state.routes[0];
  await selectRoute(first.id);
  showElevation(state.details[first.id]);
  const leave = $("hike-view").querySelector(".leave");
  leave.value = "09:00";
  leave.dispatchEvent(new Event("change"));
}

// ---------- helpers ----------

function mode(line) {
  if (line === "walk") return "walk";
  if (/^(IC|IR|ICE|EC|RE|R|S|SN|TGV|RJX|PE)\d*$/.test(line)) return "train";
  // Cable cars, gondolas, chairlifts and funiculars in red; buses, boats and trams in yellow.
  if (/^(PB|GB|LB|SL|FUN|ASC)\d*$/.test(line)) return "cable";
  return "bus";
}
function duration(min) { return `${Math.floor(min / 60)}h${String(min % 60).padStart(2, "0")}`; }
function changes(n) { return n === 0 ? t("direct") : n === 1 ? t("1 change") : t("{n} changes", { n }); }
function hhmm(value) {
  if (!value) return "--:--";
  return new Date(value).toLocaleTimeString("de-CH", { hour: "2-digit", minute: "2-digit", timeZone: "Europe/Zurich" });
}
function formatDay(iso) {
  return new Date(`${iso}T12:00:00`).toLocaleDateString(LOCALE, { weekday: "long", day: "numeric", month: "long" });
}
function shortDay(iso) {
  return new Date(`${iso}T12:00:00`).toLocaleDateString(LOCALE, { weekday: "short", day: "numeric", month: "short" });
}
function nextSaturday() {
  const d = new Date();
  d.setDate(d.getDate() + ((6 - d.getDay() + 7) % 7 || 7));
  return d.toISOString().slice(0, 10);
}
function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
}
