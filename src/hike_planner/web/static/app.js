// Swiss hike planner page.
// 1. The question goes to the agent (/api/options); route cards appear as soon as it searches.
// 2. Clicking a card draws the route; clicking the route line shows its elevation profile.
// 3. "Getting there" looks up trains directly (/api/trip): no model, no cost.

const $ = (id) => document.getElementById(id);
const COLORS = { hike: "#d4007a", train: "#1f5fbf", bus: "#e6a700", walk: "#6b6b6b" };

// ---------- map ----------

const WMTS = "https://wmts.geo.admin.ch/1.0.0";
const map = L.map("map", { zoomControl: true }).setView([46.8, 8.23], 8);
// swisstopo draws its tiles for high-density screens: detectRetina loads the next zoom
// level at half size there, so labels have a normal size.
L.tileLayer(`${WMTS}/ch.swisstopo.pixelkarte-farbe/default/current/3857/{z}/{x}/{y}.jpeg`, {
  maxZoom: 18, detectRetina: true,
  attribution: '&copy; <a href="https://www.swisstopo.admin.ch/">swisstopo</a>',
}).addTo(map);
L.tileLayer(`${WMTS}/ch.swisstopo.swisstlm3d-wanderwege/default/current/3857/{z}/{x}/{y}.png`, {
  maxZoom: 18, detectRetina: true, opacity: 0.7,
}).addTo(map);

const pinsLayer = L.layerGroup().addTo(map);
const routeLayer = L.layerGroup().addTo(map);
const tripLayer = L.layerGroup().addTo(map);
let cursor = null; // marker that follows the elevation chart

// ---------- state ----------

const state = {
  routes: [],        // cards shown, in order
  picked: false,     // true once the model has chosen its options
  origin: null,
  day: null,
  selected: null,    // route id
  details: {},       // route id -> /api/routes response
  trips: {},         // route id -> { data, out, back } selected connection indexes
};

// ---------- prompt ----------

document.querySelectorAll(".chip").forEach((chip) =>
  chip.addEventListener("click", () => { $("question").value = chip.textContent; $("question").focus(); })
);
$("question").addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); $("ask").requestSubmit(); }
});

loadModels();
loadQuota();
async function loadQuota() {
  try { showQuota((await (await fetch("/api/quota")).json()).left); } catch { /* not essential */ }
}
function showQuota(left) {
  if (left === null || left === undefined) return;
  $("quota").textContent = left === 1 ? "1 question left today" : `${left} questions left today`;
  $("quota").hidden = false;
}
async function loadModels() {
  const models = await (await fetch("/api/models")).json();
  let saved = null;
  try { saved = localStorage.getItem("model"); } catch { /* storage may be blocked */ }
  for (const m of models) {
    const opt = new Option(m.available ? m.name : `${m.name} (needs OPENROUTER_API_KEY)`, m.id);
    opt.disabled = !m.available;
    $("model").add(opt);
  }
  if (saved && models.some((m) => m.id === saved && m.available)) $("model").value = saved;
}
$("model").addEventListener("change", () => {
  try { localStorage.setItem("model", $("model").value); } catch { /* ignore */ }
});

$("ask").addEventListener("submit", async (event) => {
  event.preventDefault();
  const question = $("question").value.trim();
  if (!question) return;
  document.body.className = "explore";
  setTimeout(() => map.invalidateSize(), 50);
  resetResults();
  $("submit").disabled = true;
  setStatus("Reading your request", true);
  try {
    await streamEvents("/api/options", { question, model: $("model").value }, handleEvent);
  } catch (err) {
    showError(err.message);
  } finally {
    $("submit").disabled = false;
  }
});

async function streamEvents(url, body, onEvent) {
  const response = await fetch(url, {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  });
  if (!response.ok) {
    let detail = `Server error ${response.status}`;
    try { detail = (await response.json()).detail || detail; } catch { /* keep the status */ }
    throw new Error(detail);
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
      const data = JSON.parse(/^data: (.*)$/m.exec(raw)?.[1] ?? "null");
      onEvent(name, data);
    }
  }
}

function handleEvent(name, data) {
  if (name === "tool") {
    if (data.name === "search_routes") setStatus(`Searching routes: “${data.arguments.query}”`, true);
    else if (data.name === "plan_custom_route") setStatus(`Routing on the trail network: ${data.arguments.places.join(" → ")}`, true);
    else if (data.name === "plan_loop") setStatus(`Building a loop from ${data.arguments.start}${data.arguments.hours ? ` (about ${data.arguments.hours} h)` : ""}`, true);
    else if (data.name === "present_options") setStatus("Choosing the best options", true);
  } else if (name === "routes" && !state.picked) {
    // Search results: show them right away as candidates, without duplicates.
    const known = new Set(state.routes.map((r) => r.id));
    state.routes.push(...data.routes.filter((r) => !known.has(r.id)));
    renderCards();
    setStatus("Found routes, choosing the best", true);
  } else if (name === "options") {
    state.picked = true;
    state.origin = data.origin;
    state.day = data.day;
    state.routes = data.options;
    renderCards();
  } else if (name === "done") {
    setStatus(data.answer || "", false);
    showQuota(data.left);
    const u = data.usage;
    $("usage").textContent =
      `${u.model} · ${u.tool_calls} tool calls · ${u.seconds} s · ` +
      `${u.input_tokens.toLocaleString()} tokens in (${u.cached_tokens.toLocaleString()} cached), ` +
      `${u.output_tokens.toLocaleString()} out · $${u.cost_usd.toFixed(4)}`;
    if (!state.routes.length) setStatus(data.answer || "No routes found. Try rephrasing.", false);
  } else if (name === "error") {
    showError(data.message);
  }
}

// ---------- cards ----------

function resetResults() {
  Object.assign(state, { routes: [], picked: false, origin: null, day: null, selected: null, trips: {} });
  $("cards").innerHTML = "";
  $("usage").textContent = "";
  $("error").hidden = true;
  pinsLayer.clearLayers();
  routeLayer.clearLayers();
  tripLayer.clearLayers();
  hideElevation();
}

function setStatus(text, busy) {
  $("status").textContent = text;
  $("status").classList.toggle("busy", busy);
}

function showError(message) {
  setStatus("", false);
  $("error").textContent = message;
  $("error").hidden = false;
}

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
    if (route.custom) li.querySelector(".card-title").insertAdjacentHTML("beforeend", ` <span class="tag" title="Built on the marked trail network, not a signposted route">Trail network</span>`);
    li.querySelector(".stats").innerHTML = statsHtml(route);
    li.querySelector(".why").textContent = route.why || "";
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
  if (state.selected && state.routes.some((r) => r.id === state.selected)) {
    markSelected(state.selected);
    openCardBody(state.selected);
  } else if (bounds.isValid()) {
    map.fitBounds(bounds, { padding: [60, 60], maxZoom: 11 });
  }
}

function statsHtml(r) {
  return `<span><b>${r.distance_km}</b> km</span>` +
    `<span>↗ <b>${r.ascent_m}</b> m ↘ <b>${r.descent_m}</b> m</span>` +
    `<span>⏱ <b>${duration(r.hiking_time_min)}</b></span>` +
    `<span>▲ <b>${r.max_alt_m}</b> m</span>` +
    (r.travel_min ? `<span title="Public transport, Saturday morning">🚆 <b>${duration(r.travel_min)}</b> from ${esc(r.travel_from)}</span>` : "") +
    trailsHtml(r.trails);
}

// Only the harder trail types are shown: yellow is the default.
const TRAIL_TYPES = { 1: ["mountain", "Mountain trail (red-white): needs sure footing"], 2: ["alpine", "Alpine trail (blue-white): experienced hikers only"] };
function trailsHtml(trails) {
  if (!trails) return "";
  return Object.entries(TRAIL_TYPES)
    .filter(([rank]) => (trails[rank] || 0) >= 100)
    .map(([rank, [name, title]]) => `<span class="trail trail-${name}" title="${title}"><b>${(trails[rank] / 1000).toFixed(1)}</b> km ${name}</span>`)
    .join("");
}

function markSelected(id) {
  document.querySelectorAll(".card").forEach((card) => {
    const on = card.dataset.id === id;
    card.classList.toggle("selected", on);
    if (!on) card.querySelector(".card-body").hidden = true;
  });
}

async function selectRoute(id) {
  const card = document.querySelector(`.card[data-id="${CSS.escape(id)}"]`);
  if (state.selected === id && !card.querySelector(".card-body").hidden) return;
  state.selected = id;
  markSelected(id);
  tripLayer.clearLayers();
  hideElevation();
  card.scrollIntoView({ block: "nearest", behavior: "smooth" });
  await openCardBody(id);
}

async function openCardBody(id) {
  const card = document.querySelector(`.card[data-id="${CSS.escape(id)}"]`);
  const body = card.querySelector(".card-body");
  body.hidden = false;
  if (!state.details[id]) {
    body.innerHTML = `<p class="trip-note">Loading the route…</p>`;
    const query = state.day ? `?day=${state.day}` : "";
    const response = await fetch(`/api/routes/${encodeURIComponent(id)}${query}`);
    if (!response.ok) { body.innerHTML = `<p class="error">Could not load this route.</p>`; return; }
    state.details[id] = await response.json();
  }
  if (state.selected !== id) return; // the user clicked another card meanwhile
  const d = state.details[id];
  drawRoute(d);
  renderCardBody(body, d);
}

function renderCardBody(body, d) {
  const weather = d.forecast
    ? `<h3>Weather on ${formatDay(state.day)}</h3><p class="weather">${esc(d.forecast.summary.replace(/^.*?: /, ""))}</p>`
    : d.forecast_note ? `<h3>Weather</h3><p class="trip-note">${esc(d.forecast_note)}</p>` : "";
  body.innerHTML = `
    <h3>Along the way</h3>
    <ul class="highlights">${d.highlights.slice(0, 4).map((h) => `<li>${esc(h)}</li>`).join("")}</ul>
    ${weather}
    <div class="actions">
      <button type="button" class="secondary" data-action="elevation">Elevation profile</button>
      ${/^https:\/\//.test(d.source_url || "") ? `<a href="${esc(d.source_url)}" target="_blank" rel="noopener">Official route ↗</a>` : `<span class="trip-note">Built on the marked trail network</span>`}
    </div>
    <h3>Getting there</h3>
    <form class="trip-form">
      <label class="from">From <input name="origin" required placeholder="e.g. Zürich HB" value="${esc(state.origin || "")}"></label>
      <label>Date <input name="day" type="date" required value="${state.day || nextSaturday()}"></label>
      <label>Leave after <input name="time" type="time" required value="08:00"></label>
      <button type="submit" class="secondary primary">Find connections</button>
    </form>
    <div class="trip"></div>`;
  body.querySelector('[data-action="elevation"]').addEventListener("click", () => showElevation(d));
  body.querySelector(".trip-form").addEventListener("submit", (e) => {
    e.preventDefault();
    const f = new FormData(e.target);
    findTrip(d, body.querySelector(".trip"), f.get("origin"), f.get("day"), f.get("time"));
  });
  if (state.trips[d.id]) renderTrip(d, body.querySelector(".trip"));
}

// ---------- route on the map ----------

// Fit the map to `bounds`, leaving room at the bottom when the elevation panel is open.
function fit(bounds, maxZoom = 14) {
  const panel = $("elevation");
  const bottom = panel.hidden ? 40 : panel.offsetHeight + 50;
  map.fitBounds(bounds, { paddingTopLeft: [40, 40], paddingBottomRight: [40, bottom], maxZoom });
}

function routeBounds() {
  const bounds = L.latLngBounds([]);
  routeLayer.eachLayer((layer) => layer.getBounds && bounds.extend(layer.getBounds()));
  tripLayer.eachLayer((layer) => layer.getBounds && bounds.extend(layer.getBounds()));
  return bounds;
}

function drawRoute(d) {
  routeLayer.clearLayers();
  const latlngs = d.profile.map((p) => [p[2], p[3]]);
  // White casing so the line reads on top of the busy national map.
  L.polyline(latlngs, { color: "#fff", weight: 9, opacity: 0.9 }).addTo(routeLayer);
  const line = L.polyline(latlngs, { color: COLORS.hike, weight: 5 })
    .bindTooltip("Click for the elevation profile", { sticky: true })
    .on("click", () => showElevation(d))
    .addTo(routeLayer);
  for (const [latlng, label] of [[latlngs[0], `Start · ${d.start_stop?.name ?? ""}`], [latlngs.at(-1), `End · ${d.end_stop?.name ?? ""}`]]) {
    L.circleMarker(latlng, { radius: 7, color: "#fff", weight: 2, fillColor: COLORS.hike, fillOpacity: 1 })
      .bindTooltip(label).addTo(routeLayer);
  }
  $("legend").hidden = false;
  fit(line.getBounds());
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
  $("elevation-title").textContent =
    `${d.title} · ${d.distance_km} km · ↗ ${d.ascent_m} m ↘ ${d.descent_m} m · ${duration(d.hiking_time_min)}`;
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
  box.innerHTML = `<svg viewBox="0 0 ${w} ${h}" role="img" aria-label="Elevation profile">
    ${grid}<path class="chart-area" d="${area}"/><path class="chart-line" d="${line}"/>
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
    tip.textContent = `${p[0].toFixed(1)} km · ${p[1]} m`;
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
  box.innerHTML = `<p class="trip-note">Looking up connections…</p>`;
  state.origin = origin;
  const params = new URLSearchParams({ route_id: d.id, origin, day, depart_after: time });
  const response = await fetch(`/api/trip?${params}`);
  if (!response.ok) { box.innerHTML = `<p class="error">No connections found. Check the place name.</p>`; return; }
  state.trips[d.id] = { data: await response.json(), out: 0, back: 0 };
  renderTrip(d, box);
}

function renderTrip(d, box) {
  const t = state.trips[d.id];
  const { data } = t;
  if (!data.outbound.length) {
    box.innerHTML = `<p class="trip-note">No connections to ${esc(data.start_stop.name)}. Check the place name.</p>`;
    return;
  }
  const list = (conns, which) => `<ul class="conns">${conns.map((c, i) => `
      <li><button type="button" class="conn ${t[which] === i ? "active" : ""}" data-which="${which}" data-i="${i}">
        <span class="conn-head"><b>${hhmm(c.departure)} → ${hhmm(c.arrival)}</b>
          <span class="conn-meta">${c.duration_min} min · ${changes(c.transfers)}</span></span>
        <span class="conn-meta">${c.legs.filter((l) => l.line !== "walk").map((l) => `<span class="badge ${mode(l.line)}">${esc(l.line)}</span>`).join(" ")}</span>
        <span class="conn-legs">${c.legs.map(legHtml).join("")}</span>
      </button></li>`).join("")}</ul>`;
  box.innerHTML = `
    <p class="trip-note">To the start at <b>${esc(data.start_stop.name)}</b></p>${list(data.outbound, "out")}
    <p class="trip-note">Back from <b>${esc(data.end_stop.name)}</b>, after finishing around
      <b>${hhmm(data.expected_finish)}</b> (${duration(data.hike_min)} with breaks)</p>
    ${data.return.length ? list(data.return, "back") : `<p class="trip-note">No connections back found.</p>`}`;
  box.querySelectorAll(".conn").forEach((button) =>
    button.addEventListener("click", () => {
      t[button.dataset.which] = +button.dataset.i;
      renderTrip(d, box);
    })
  );
  drawTrip(data.outbound[t.out], data.return[t.back]);
}

function legHtml(l) {
  return `<span class="leg"><span>${hhmm(l.departure)}</span><span class="badge ${mode(l.line)}">${esc(l.line)}</span><span>${esc(l.from_stop)} → ${esc(l.to_stop)} ${hhmm(l.arrival)}</span></span>`;
}

function drawTrip(outbound, back) {
  tripLayer.clearLayers();
  drawConnection(back, true); // underneath, so the way there stays on top where they share track
  drawConnection(outbound, false);
  fit(routeBounds(), 13);
}

// The way there is solid, the way back dashed and lighter; arrows show the direction
// and white dots mark where to board, with the time and line on hover.
function drawConnection(c, back) {
  if (!c) return;
  const rides = c.legs.filter((l) => l.path.length >= 2);
  for (const leg of rides) {
    const kind = mode(leg.line);
    const color = COLORS[kind];
    const ride = kind === "walk" ? "Walk" : leg.line;
    const tip = esc(`${back ? "Back" : "There"} · ${ride} ${hhmm(leg.departure)} ${leg.from_stop} → ${hhmm(leg.arrival)} ${leg.to_stop}`);
    tripLayer.addLayer(L.polyline(leg.path, {
      color, weight: kind === "walk" ? 3 : 4, opacity: back ? 0.65 : 0.95,
      dashArray: kind === "walk" ? "4 6" : back ? "10 8" : null,
    }).bindTooltip(tip, { sticky: true }));
    if (kind === "walk") continue;
    addArrows(leg.path, color, back);
    tripLayer.addLayer(stopDot(leg.path[0], color, `${hhmm(leg.departure)} ${leg.from_stop} · ${leg.line}`));
  }
  const last = rides.at(-1);
  if (last) tripLayer.addLayer(stopDot(last.path.at(-1), COLORS[mode(last.line)], `${hhmm(last.arrival)} ${last.to_stop}`));
}

function stopDot(latlng, color, text) {
  return L.circleMarker(latlng, { radius: 5, color, weight: 2, fillColor: "#fff", fillOpacity: 1 })
    .bindTooltip(esc(text), { direction: "top", offset: [0, -6] });
}

// Arrowheads spread along a leg, about one per 10 km (at least one, at most eight).
// Angles are taken in map pixels, which keep their direction at every zoom.
function addArrows(path, color, back) {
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
    const t = (target - cum[i - 1]) / (cum[i] - cum[i - 1] || 1);
    const at = map.unproject(L.point(a.x + (b.x - a.x) * t, a.y + (b.y - a.y) * t), 12);
    const angle = (Math.atan2(b.y - a.y, b.x - a.x) * 180) / Math.PI;
    tripLayer.addLayer(L.marker(at, {
      interactive: false, keyboard: false,
      icon: L.divIcon({
        className: "", iconSize: [14, 14],
        html: `<div class="trip-arrow${back ? " back" : ""}" style="transform: rotate(${angle.toFixed(1)}deg)"><i style="background: ${color}"></i></div>`,
      }),
    }));
  }
}

// ---------- demo ----------

// /#demo replays a recorded agent run (static/demo.json): no API key, no cost.
if (location.hash === "#demo") playDemo();

async function playDemo() {
  const demo = await (await fetch("/static/demo.json")).json();
  $("question").value = demo.question;
  document.body.className = "explore";
  setTimeout(() => map.invalidateSize(), 50);
  resetResults();
  setStatus("Reading your request (recorded demo)", true);
  for (const { event, data } of demo.events) {
    await new Promise((r) => setTimeout(r, 400));
    handleEvent(event, data);
  }
  // Then walk through the clicks: first card, elevation profile, trains from the origin.
  const first = state.routes[0];
  await selectRoute(first.id);
  showElevation(state.details[first.id]);
  const body = document.querySelector(`.card[data-id="${CSS.escape(first.id)}"] .card-body`);
  body.querySelector('input[name="time"]').value = "09:00";
  await findTrip(state.details[first.id], body.querySelector(".trip"), state.origin || "Zürich HB", state.day || nextSaturday(), "09:00");
}

// ---------- helpers ----------

function mode(line) {
  if (line === "walk") return "walk";
  // Trains; everything else (B = bus, BAT = boat, PB/GB = cable car, FUN, T = tram) in yellow.
  return /^(IC|IR|ICE|EC|RE|R|S|SN|TGV|RJX|PE)\d*$/.test(line) ? "train" : "bus";
}
function duration(min) { return `${Math.floor(min / 60)}h${String(min % 60).padStart(2, "0")}`; }
function changes(n) { return n === 0 ? "direct" : `${n} change${n > 1 ? "s" : ""}`; }
function hhmm(value) {
  if (!value) return "--:--";
  return new Date(value).toLocaleTimeString("de-CH", { hour: "2-digit", minute: "2-digit", timeZone: "Europe/Zurich" });
}
function formatDay(iso) {
  return new Date(`${iso}T12:00:00`).toLocaleDateString("en-GB", { weekday: "long", day: "numeric", month: "long" });
}
function nextSaturday() {
  const d = new Date();
  d.setDate(d.getDate() + ((6 - d.getDay() + 7) % 7 || 7));
  return d.toISOString().slice(0, 10);
}
function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
}
