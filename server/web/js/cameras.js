// Cameras: connection list with live previews, editing addresses, and sensor settings of the ESP32 firmware.
import { api, esc, guard, openModal, store, toast } from "./core.js";

let root;
let visible = false;
let editing = null;       // array of camera configs while the edit form is open
let lastKey = "";

export function mount(el) { root = el; }

export function onShow() { visible = true; lastKey = ""; update(store.state); }

export function onHide() {
  visible = false;
  // stop the MJPEG previews (they cost WLAN bandwidth on the cameras)
  root?.querySelectorAll("img.live").forEach((img) => { img.src = ""; });
  lastKey = "";
}

export function update(state) {
  if (!root || !visible || !state) return;
  if (editing) return;
  const key = JSON.stringify([state.simulation, state.cameras?.map((c) => [c.id, c.name, c.url, c.connected, c.calibrated])]);
  if (key !== lastKey) { lastKey = key; render(state); }
  else updateStats(state);
}

function render(state) {
  const cams = state.cameras || [];
  root.innerHTML = `
    <div class="stack">
      <div class="card">
        <div class="row spread">
          <h2 style="margin:0">Kameras</h2>
          ${state.simulation ? `<span class="badge warn">Demo-Modus</span>` : `<button class="btn sm" data-edit>Bearbeiten</button>`}
        </div>
        ${state.simulation
          ? `<p class="muted small">Es laufen zwei simulierte Kameras. Echte Kameras nutzt du nach dem Ausschalten des Demo-Modus in den Einstellungen.</p>`
          : `<p class="muted small">Jede ESP32-Kamera bekommt eine feste IP (DHCP-Reservierung im Router). Der Server holt den Bildstrom
              selbst ab (<code>http://IP:81/stream</code>), auf der Kamera muss also nichts eingetragen werden.</p>`}
      </div>
      ${!cams.length ? `<div class="card"><p>Noch keine Kamera eingetragen.</p><button class="btn primary" data-edit>Kamera hinzufügen</button></div>` : ""}
      <div class="grid two">
        ${cams.map((c) => `
          <div class="card cam-card stack" data-cam="${esc(c.id)}">
            <div class="row spread">
              <strong>${esc(c.name)} <span class="muted small">(${esc(c.id)})</span></strong>
              <span class="row">
                ${c.connected ? `<span class="badge ok">online</span>` : `<span class="badge err">offline</span>`}
                ${c.calibrated ? `<span class="badge ok">kalibriert</span>` : `<a class="badge warn" href="#calibrate">nicht kalibriert</a>`}
              </span>
            </div>
            <img class="live" alt="Livebild ${esc(c.name)}" src="${c.connected ? `api/cameras/${encodeURIComponent(c.id)}/live?width=640&fps=4` : ""}">
            <dl class="kv" data-stats></dl>
            ${state.simulation ? "" : `<div class="row">
              <button class="btn sm" data-settings="${esc(c.id)}" ${c.connected ? "" : "disabled"}>Bildeinstellungen</button>
              <a class="btn sm ghost" href="${esc(c.url.startsWith("http") ? c.url : "http://" + c.url)}" target="_blank" rel="noopener">Kamera-Seite ↗</a></div>`}
          </div>`).join("")}
      </div>
    </div>`;
  root.querySelectorAll("[data-edit]").forEach((b) => (b.onclick = () => startEdit(state)));
  root.querySelectorAll("[data-settings]").forEach((b) => (b.onclick = () => settingsDialog(b.dataset.settings)));
  updateStats(state);
}

function updateStats(state) {
  for (const c of state.cameras || []) {
    const dl = root.querySelector(`[data-cam="${CSS.escape(c.id)}"] [data-stats]`);
    if (!dl) continue;
    const motion = state.engine?.cameras?.[c.id]?.motion;
    const h = c.health || {};
    const num = (v, d = 1) => (v === null || v === undefined ? "–" : Number(v).toFixed(d).replace(".", ","));
    const calib = !c.calibrated ? "–"
      : c.auto_refined ? `auto-feinjustiert · ${num(c.edge_rms_px, 2)} px${c.distortion_k1 ? ` · Verzeichnung k1 ${num(c.distortion_k1, 3)}` : ""}`
      : `${num(c.calibration_rms_px, 2)} px (nur Klickpunkte)`;
    const warns = [...(h.warnings || []), ...(c.calibration_warning ? [`Kalibrierung prüfen: ${c.calibration_warning}`] : [])];
    dl.innerHTML = `
      <dt>Adresse</dt><dd>${esc(c.url)}</dd>
      <dt>Auflösung</dt><dd>${c.resolution ? c.resolution.join(" × ") : "–"}</dd>
      <dt>Bildrate</dt><dd>${c.fps ?? 0} fps ${c.kbps ? `· ${Math.round(c.kbps)} kB/s` : ""}</dd>
      <dt>Bewegung</dt><dd>${motion !== undefined ? (motion * 100).toFixed(2) + " %" : "–"}</dd>
      <dt>Kalibrierung</dt><dd>${calib}</dd>
      ${c.tracking ? `<dt>Nachgeführt</dt><dd>${c.tracking.count}× · zuletzt ${num(c.tracking.shift_px)} px</dd>` : ""}
      ${h.brightness !== undefined ? `<dt>Bildqualität</dt><dd>Helligkeit ${Math.round(h.brightness)} · Schärfe ${Math.round(h.sharpness)}${h.edge_points ? ` · ${h.edge_points} Board-Kanten` : ""}</dd>` : ""}
      ${warns.map((w) => `<dt></dt><dd class="small" style="color:var(--amber)">⚠ ${esc(w)}</dd>`).join("")}
      ${c.last_error ? `<dt>Fehler</dt><dd style="color:var(--red)">${esc(c.last_error)}</dd>` : ""}`;
  }
}

// --------------------------------------------------------------------------- edit list
function startEdit(state) {
  editing = (state.cameras || []).map((c) => ({ id: c.id, name: c.name, url: c.url, stream_url: c.stream_url || "", enabled: c.enabled !== false }));
  if (!editing.length) editing.push({ id: "a", name: "Kamera A", url: "", stream_url: "", enabled: true });
  renderEdit();
}

function renderEdit() {
  root.innerHTML = `
    <div class="card stack">
      <h2>Kameras bearbeiten</h2>
      ${editing.map((c, i) => `
        <div class="card tight stack" style="background:var(--bg-2)">
          <div class="grid" style="grid-template-columns: 90px 1fr">
            <label class="field">ID<input type="text" data-f="id" data-i="${i}" value="${esc(c.id)}" maxlength="24"></label>
            <label class="field">Name<input type="text" data-f="name" data-i="${i}" value="${esc(c.name)}" maxlength="30"></label>
          </div>
          <label class="field">IP-Adresse oder URL<input type="text" data-f="url" data-i="${i}" value="${esc(c.url)}" placeholder="192.168.178.50"></label>
          <details><summary class="muted small">Erweitert</summary>
            <label class="field" style="margin-top:8px">Stream-URL (leer = http://IP:81/stream)<input type="text" data-f="stream_url" data-i="${i}" value="${esc(c.stream_url)}"></label>
          </details>
          <div class="row spread">
            <label class="row small"><span class="switch"><input type="checkbox" data-f="enabled" data-i="${i}" ${c.enabled ? "checked" : ""}><span></span></span> aktiv</label>
            <button class="btn sm danger" data-del="${i}">Entfernen</button>
          </div>
        </div>`).join("")}
      <div class="row">
        <button class="btn" data-add ${editing.length >= 4 ? "disabled" : ""}>+ Kamera</button>
        <span style="flex:1"></span>
        <button class="btn ghost" data-cancel>Abbrechen</button>
        <button class="btn primary" data-save>Speichern</button>
      </div>
    </div>`;
  root.querySelectorAll("[data-f]").forEach((inp) => {
    inp.oninput = inp.onchange = () => {
      const c = editing[+inp.dataset.i];
      c[inp.dataset.f] = inp.type === "checkbox" ? inp.checked : inp.value;
    };
  });
  root.querySelectorAll("[data-del]").forEach((b) => (b.onclick = () => { editing.splice(+b.dataset.del, 1); renderEdit(); }));
  root.querySelector("[data-add]").onclick = () => {
    const used = new Set(editing.map((c) => c.id));
    const id = "abcd".split("").find((x) => !used.has(x)) || `cam${editing.length + 1}`;
    editing.push({ id, name: `Kamera ${id.toUpperCase()}`, url: "", stream_url: "", enabled: true });
    renderEdit();
  };
  root.querySelector("[data-cancel]").onclick = () => { editing = null; lastKey = ""; update(store.state); };
  root.querySelector("[data-save]").onclick = async () => {
    const r = await guard(() => api("/api/cameras", { method: "PUT", body: editing }), "Kameras gespeichert");
    if (r) { editing = null; lastKey = ""; update(r); }
  };
}

// --------------------------------------------------------------------------- sensor settings (firmware API)
const SLIDERS = [
  ["brightness", "Helligkeit", -2, 2], ["contrast", "Kontrast", -2, 2], ["saturation", "Sättigung", -2, 2],
  ["sharpness", "Schärfe", -2, 2], ["quality", "JPEG-Qualität (klein = besser)", 4, 40],
  ["ae_level", "Belichtungskorrektur", -2, 2], ["aec_value", "Belichtungszeit (manuell)", 0, 1200],
  ["agc_gain", "Verstärkung (manuell)", 0, 30],
];
const SWITCHES = [["aec", "Automatische Belichtung"], ["agc", "Automatische Verstärkung"], ["awb", "Automatischer Weißabgleich"],
  ["hmirror", "Horizontal spiegeln"], ["vflip", "Vertikal spiegeln"]];

async function settingsDialog(cid) {
  const s = await guard(() => api(`/api/cameras/${encodeURIComponent(cid)}/settings`));
  if (!s) return;
  const sizes = s.framesizes || ["VGA", "SVGA", "HD", "SXGA", "UXGA", "FHD"];
  const html = `
    <div class="banner info small" style="margin-bottom:12px">Für eine zuverlässige Erkennung muss sich das Bild zwischen zwei Würfen
      nicht verändern. Licht einschalten, kurz warten, dann <strong>Belichtung fixieren</strong>.</div>
    <div class="row" style="margin-bottom:12px">
      <button class="btn ${s.locked ? "" : "primary"}" data-lock="${s.locked ? 0 : 1}">${s.locked ? "🔓 Fixierung lösen" : "🔒 Belichtung & Weißabgleich fixieren"}</button>
      ${s.locked ? `<span class="badge ok">fixiert</span>` : `<span class="badge warn">automatisch</span>`}
    </div>
    <div class="settings-list">
      <div class="item"><div>Auflösung<div class="desc">${s.crop
        ? "Gilt nur ohne Bildausschnitt. Mit Ausschnitt bestimmt dieser die Bildgröße."
        : "HD (1280×720) ist ein guter Kompromiss aus Schärfe und Bildrate."}</div></div>
        <select data-k="framesize" style="width:auto" ${s.crop ? "disabled" : ""}>${sizes.map((f) => `<option ${f === s.framesize ? "selected" : ""}>${f}</option>`).join("")}</select></div>
      ${s.crop_supported ? `<div class="item"><div>Bildausschnitt<div class="desc">${s.crop
        ? `aktiv: ${s.out_w}×${s.out_h} px (${s.crop_scale} %). Nur dieser Teil des Sensors wird über das WLAN übertragen.`
        : "aus: Es wird das ganze Bild übertragen. Mit einem Ausschnitt um die Scheibe sinkt die Datenmenge, und die Qualität kann steigen."}</div></div>
        <button class="btn sm" data-crop>${s.crop ? "Ändern" : "Einstellen"}</button></div>` : ""}
      ${SWITCHES.map(([k, l]) => `<div class="item"><div>${l}</div><label class="switch"><input type="checkbox" data-k="${k}" ${s[k] ? "checked" : ""}><span></span></label></div>`).join("")}
      ${SLIDERS.map(([k, l, min, max]) => s[k] === undefined ? "" : `<div class="item" style="flex-wrap:wrap"><div style="flex:1 1 160px">${l} <span class="muted" data-out="${k}">${s[k]}</span></div>
        <input type="range" min="${min}" max="${max}" step="1" value="${s[k]}" data-k="${k}" style="flex:1 1 200px"></div>`).join("")}
    </div>
    <p class="muted small">Änderungen werden sofort übernommen und auf der Kamera gespeichert. Nach Änderungen die Kalibrierung prüfen.</p>`;
  openModal("Bildeinstellungen", html, (body, close) => {
    let timer;
    const send = (k, v) => {
      clearTimeout(timer);
      timer = setTimeout(() => guard(() => api(`/api/cameras/${encodeURIComponent(cid)}/settings`, { method: "POST", body: { [k]: v } })), 250);
    };
    body.querySelectorAll("[data-k]").forEach((inp) => {
      inp.oninput = () => {
        const k = inp.dataset.k;
        const v = inp.type === "checkbox" ? inp.checked : inp.type === "range" ? Number(inp.value) : inp.value;
        const out = body.querySelector(`[data-out="${k}"]`);
        if (out) out.textContent = v;
        send(k, v);
      };
    });
    const cropBtn = body.querySelector("[data-crop]");
    if (cropBtn) cropBtn.onclick = () => { clearTimeout(timer); cropDialog(cid, s); };
    body.querySelector("[data-lock]").onclick = async (e) => {
      const on = e.target.dataset.lock === "1";
      const r = await guard(() => api(`/api/cameras/${encodeURIComponent(cid)}/lock`, { method: "POST", body: { on } }));
      if (r) { toast(on ? "Belichtung fixiert" : "Automatik aktiv"); close(); settingsDialog(cid); }
    };
  });
}

// --------------------------------------------------------------------------- sensor crop (OV5640)
// The camera shows its whole sensor field (SVGA preview) while the frame is drawn; detection is paused by the
// server meanwhile. Coordinates are fractions of the field; the firmware snaps them to its pixel grid.
const CROP_SCALES = [[100, "100 % (volle Sensorschärfe)"], [75, "75 %"], [50, "50 % (halbe Größe, rauscharm)"]];
const PREVIEW_SIZE = [800, 600];

async function cropDialog(cid, s) {
  const enc = encodeURIComponent(cid);
  const SW = s.sensor_w || 2560, SH = s.sensor_h || 1920;
  const before = (s.out_w || 0) * (s.out_h || 0);
  let rect = s.crop ? { x: s.crop_x / SW, y: s.crop_y / SH, w: s.crop_w / SW, h: s.crop_h / SH }
    : { x: 0.2, y: 0.15, w: 0.6, h: 0.7 };
  let scale = s.crop ? s.crop_scale : 100;
  const started = await guard(() => api(`/api/cameras/${enc}/settings`, { method: "POST", body: { crop_edit: true } }));
  if (!started) return;

  let done = false;
  const finish = (body, okText) => {
    if (done) return Promise.resolve(undefined);
    done = true;
    return guard(() => api(`/api/cameras/${enc}/settings`, { method: "POST", body: { ...body, crop_edit: false } }), okText);
  };

  const html = `
    <p class="muted small" style="margin-top:0">Ziehe den Rahmen um die Dartscheibe und lass etwas Rand. Nur dieser Teil wird übertragen.
      Während der Auswahl ist die Erkennung pausiert.</p>
    <div class="crop-stage" data-stage>
      <img data-img alt="Ganzes Sensorbild">
      <div class="crop-wait" data-wait>Kamera schaltet auf das ganze Bild um …</div>
      <div class="crop-rect" data-rect><span data-h="nw"></span><span data-h="ne"></span><span data-h="sw"></span><span data-h="se"></span></div>
    </div>
    <div class="settings-list" style="margin-top:12px">
      <div class="item"><div>Auflösung im Ausschnitt<div class="desc" data-info></div></div>
        <select data-scale style="width:auto">${CROP_SCALES.map(([v, l]) => `<option value="${v}" ${v === scale ? "selected" : ""}>${l}</option>`).join("")}</select></div>
    </div>
    <div class="row" style="margin-top:12px">
      <button class="btn ghost" data-off ${s.crop ? "" : "disabled"}>Ganzes Bild</button>
      <span style="flex:1"></span>
      <button class="btn ghost" data-cancel>Abbrechen</button>
      <button class="btn primary" data-apply>Übernehmen</button>
    </div>
    <p class="muted small">Nach dem Übernehmen die Kamera neu kalibrieren, weil sich alle Bildpunkte verschieben.</p>`;

  const dlg = openModal("Bildausschnitt", html, (body, close) => {
    const stage = body.querySelector("[data-stage]");
    const box = body.querySelector("[data-rect]");
    const img = body.querySelector("[data-img]");
    const info = body.querySelector("[data-info]");
    const MINW = 256 / SW, MINH = 128 / SH;
    const clamp = (v, lo, hi) => Math.min(Math.max(v, lo), hi);

    const outSize = () => {
      const cw = clamp(Math.round((rect.w * SW) / 64) * 64, 256, SW);
      const ch = clamp(Math.round((rect.h * SH) / 32) * 32, 128, SH);
      let sc = scale;
      while (sc > 50 && s.max_pixels && (cw * sc / 100) * (ch * sc / 100) > s.max_pixels) sc = sc === 100 ? 75 : 50;
      return { w: cw * sc / 100, h: ch * sc / 100, sc };
    };
    const draw = () => {
      Object.assign(box.style, { left: `${rect.x * 100}%`, top: `${rect.y * 100}%`, width: `${rect.w * 100}%`, height: `${rect.h * 100}%` });
      const o = outSize();
      const share = before ? Math.round((o.w * o.h * 100) / before) : null;
      info.textContent = `Ergebnis ${o.w}×${o.h} px` + (o.sc !== scale ? ` (für den Bildspeicher auf ${o.sc} % verkleinert)` : "")
        + (share !== null ? ` · ${share} % der Pixel von bisher (${s.out_w}×${s.out_h})` : "");
    };

    const pos = (e) => {
      const r = stage.getBoundingClientRect();
      return { x: clamp((e.clientX - r.left) / r.width, 0, 1), y: clamp((e.clientY - r.top) / r.height, 0, 1) };
    };
    let drag = null;
    stage.onpointerdown = (e) => {
      const p = pos(e);
      const h = e.target.dataset?.h;
      if (h) drag = { mode: h, start: p, r: { ...rect } };
      else if (e.target === box) drag = { mode: "move", start: p, r: { ...rect } };
      else drag = { mode: "se", start: p, r: { x: p.x, y: p.y, w: 0, h: 0 } };
      stage.setPointerCapture(e.pointerId);
      e.preventDefault();
    };
    stage.onpointermove = (e) => {
      if (!drag) return;
      const p = pos(e);
      const dx = p.x - drag.start.x, dy = p.y - drag.start.y;
      const r = drag.r;
      if (drag.mode === "move") {
        rect = { ...r, x: clamp(r.x + dx, 0, 1 - r.w), y: clamp(r.y + dy, 0, 1 - r.h) };
      } else {
        let x1 = r.x, y1 = r.y, x2 = r.x + r.w, y2 = r.y + r.h;
        const west = drag.mode.includes("w"), north = drag.mode.includes("n");
        if (west) x1 = clamp(x1 + dx, 0, x2 - MINW); else x2 = clamp(x2 + dx, x1 + MINW, 1);
        if (north) y1 = clamp(y1 + dy, 0, y2 - MINH); else y2 = clamp(y2 + dy, y1 + MINH, 1);
        if (x2 > 1) { x1 -= x2 - 1; x2 = 1; }
        if (y2 > 1) { y1 -= y2 - 1; y2 = 1; }
        rect = { x: Math.max(x1, 0), y: Math.max(y1, 0), w: x2 - Math.max(x1, 0), h: y2 - Math.max(y1, 0) };
      }
      draw();
    };
    stage.onpointerup = stage.onpointercancel = () => { drag = null; };

    body.querySelector("[data-scale]").onchange = (e) => { scale = Number(e.target.value); draw(); };
    body.querySelector("[data-cancel]").onclick = () => close();
    body.querySelector("[data-off]").onclick = async () => {
      if (await finish({ crop: false }, "Ausschnitt aus: Es wird wieder das ganze Bild übertragen")) close();
      else done = false;
    };
    body.querySelector("[data-apply]").onclick = async () => {
      const r = await finish({
        crop: true, crop_scale: scale,
        crop_x: Math.round(rect.x * SW), crop_y: Math.round(rect.y * SH),
        crop_w: Math.round(rect.w * SW), crop_h: Math.round(rect.h * SH),
      }, "Ausschnitt übernommen. Bitte die Kamera neu kalibrieren.");
      if (r) close();
      else done = false;   // camera did not answer: stay in the dialog
    };
    draw();

    // show the live picture once the camera sends the whole-field preview
    (async () => {
      for (let i = 0; i < 40 && !done; i++) {
        const cams = await api("/api/cameras").catch(() => null);
        const c = cams?.find((x) => x.id === cid);
        if (c?.resolution && c.resolution[0] === PREVIEW_SIZE[0] && c.resolution[1] === PREVIEW_SIZE[1]) {
          await new Promise((res) => setTimeout(res, 300));
          if (done) return;
          img.src = `api/cameras/${enc}/live?width=${PREVIEW_SIZE[0]}&fps=5`;
          body.querySelector("[data-wait]").hidden = true;
          return;
        }
        await new Promise((res) => setTimeout(res, 500));
      }
      if (!done) body.querySelector("[data-wait]").textContent = "Kein Vorschaubild von der Kamera. Abbrechen und erneut versuchen.";
    })();
  });
  dlg.addEventListener("close", () => {
    const img = dlg.querySelector("[data-img]");
    if (img) img.src = "";
    finish({}, null);
  }, { once: true });
}
