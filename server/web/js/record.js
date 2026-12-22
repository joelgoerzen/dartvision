// Test recording: record real throws with the truth, export them as one file for replay and tuning.
import { api, esc, fmtTime, guard, onEvent, openModal, store, toast } from "./core.js";
import { pickHit } from "./picker.js";

let root;
let visible = false;
let events = [];
let list = null;
let lastSig = "";
let refreshTimer = null;
let busy = false;
let exactOpen = false;      // the optional confirm / correct section stays open while recording

const CONDITIONS = ["Tageslicht", "Kunstlicht", "Abends / dunkel", "Ringlicht an", "Ringlicht aus",
  "Person vor dem Board", "Kamera nachjustiert"];
const COVERAGE = [
  ["single", "Single", 20], ["double", "Double", 10], ["triple", "Triple", 10], ["bull", "Bull", 3],
  ["outer_bull", "25", 3], ["near_wire", "nah am Draht", 10], ["miss", "außerhalb", 2],
];
const KIND = { dart: "Dart", takeout: "Darts gezogen", removal: "Dart entfernt", disturbance: "Störung",
  undetected: "Nicht lokalisiert", none: "Keine Änderung" };
const REASON = { start: "Start", manual: "Manuell", calibration: "Nach Kalibrierung", recording: "Aufnahme-Start", demo: "Demo" };

const fmtMB = (b) => `${(b / 1e6).toFixed(b > 1e8 ? 0 : 1).replace(".", ",")} MB`;
const fmtPct = (v) => (v == null ? "–" : `${(v * 100).toFixed(1).replace(".", ",")} %`);
const fmtDur = (s) => { s = Math.max(0, Math.round(s)); const m = Math.floor(s / 60); return `${Math.floor(m / 60) ? `${Math.floor(m / 60)} h ` : ""}${m % 60} min ${s % 60 ? `${s % 60} s` : ""}`.trim(); };
const clock = (ts) => new Date(ts * 1000).toLocaleTimeString("de-DE");
const rec = () => store.state?.recording;
const active = () => !!rec()?.active;

export function mount(el) {
  root = el;
  for (const t of ["detection", "takeout", "removal", "undetected", "disturbance", "reference", "recording"]) {
    onEvent(t, () => visible && active() && scheduleRefresh());
  }
}

export async function onShow() {
  visible = true;
  lastSig = "";
  await refresh();
}
export function onHide() { visible = false; }

export function update() {
  if (!visible) return;
  const r = rec();
  const sig = r?.active ? `${r.id}|${JSON.stringify(r.summary)}|${r.condition}` : `idle|${r?.message || ""}`;
  if (sig === lastSig) {
    if (r?.active) renderHead();
    return;
  }
  lastSig = sig;
  scheduleRefresh();
}

function scheduleRefresh() {
  clearTimeout(refreshTimer);
  refreshTimer = setTimeout(refresh, 250);
}

async function refresh() {
  if (busy) return scheduleRefresh();
  busy = true;
  try {
    if (active()) {
      const d = await api(`/api/recordings/${encodeURIComponent(rec().id)}?limit=80`);
      events = d.events || [];
      renderActive();
    } else {
      list = (await api("/api/recordings")).recordings;
      renderIdle();
    }
  } catch (e) {
    root.innerHTML = `<div class="banner err">${esc(e.message)}</div>`;
  } finally {
    busy = false;
  }
}

// =========================================================================== idle: start + list

function renderIdle() {
  const msg = rec()?.message;
  root.innerHTML = `
    <div class="stack">
      ${msg ? `<div class="banner warn">${esc(msg)}</div>` : ""}
      <div class="card">
        <h2>Testaufnahme</h2>
        <ol class="steps">
          <li>Board leeren und <b>Aufnahme starten</b>.</li>
          <li><b>Rund 20 Darts werfen</b>, wie immer in Dreierrunden ziehen. Nichts bestätigen, nichts korrigieren.</li>
          <li><b>Beenden</b>, exportieren, Datei weitergeben.</li>
        </ol>
        <p class="muted small">Die Bilder zeigen, wo jeder Dart wirklich steckt. Gespeichert werden nur Bilder des Boards, Kalibrierung und
          Einstellungen, keine Kamera-Adressen. Alles bleibt auf diesem Gerät, bis du exportierst.</p>
        <details class="howto"><summary>Name, Notizen, Bildformat</summary>
          <div class="grid two" style="margin-top:12px">
            <label class="field">Name<input type="text" data-name maxlength="80" placeholder="z. B. Test LED 1"></label>
            <label class="field">Bildformat
              <div class="seg" data-format><button data-v="jpg" class="on">JPEG</button><button data-v="png">PNG (verlustfrei)</button></div>
              <span class="small" data-format-hint>≈ 0,5 MB pro Wurf, für Tests ausreichend</span></label>
          </div>
          <label class="field" style="margin-top:12px">Aufbau / Notizen
            <textarea data-notes rows="3" maxlength="2000" placeholder="Board, Kameras (Position, Abstand), Licht, Besonderheiten"></textarea></label>
          <label class="row check" style="margin-top:12px"><input type="checkbox" data-ref checked>
            <span>Board ist leer – Aufnahme mit frischem Referenzbild beginnen</span></label>
        </details>
        <div class="row" style="justify-content:flex-end;margin-top:14px">
          <button class="btn primary big" data-start style="flex:0 1 280px">● Aufnahme starten</button></div>
      </div>
      <div class="card">
        <h3>Aufnahmen</h3>
        ${list?.length ? `<div class="rec-list">${list.map(recRow).join("")}</div>` : `<p class="muted">Noch keine Aufnahmen.</p>`}
      </div>
    </div>`;
  let format = "jpg";
  root.querySelectorAll("[data-format] button").forEach((b) => (b.onclick = () => {
    format = b.dataset.v;
    root.querySelectorAll("[data-format] button").forEach((x) => x.classList.toggle("on", x === b));
    root.querySelector("[data-format-hint]").textContent = format === "png"
      ? "≈ 3 MB pro Wurf – nur wenn feinste Details zählen" : "≈ 0,5 MB pro Wurf, für Tests ausreichend";
  }));
  root.querySelector("[data-start]").onclick = async (ev) => {
    ev.currentTarget.disabled = true;
    const r = await guard(() => api("/api/recordings", { method: "POST", body: {
      name: root.querySelector("[data-name]").value, notes: root.querySelector("[data-notes]").value,
      image_format: format, new_reference: root.querySelector("[data-ref]").checked } }), "Aufnahme läuft");
    if (r) { store.state.recording = r; lastSig = ""; refresh(); } else ev.currentTarget.disabled = false;
  };
  bindList();
}

function recRow(r) {
  const s = r.summary || {};
  const base = `/api/recordings/${encodeURIComponent(r.id)}`;
  return `<div class="rec-item">
    <div class="rec-info">
      <strong>${esc(r.name || r.id)}</strong>${r.simulation ? ` <span class="badge">Demo</span>` : ""}${r.active ? ` <span class="badge err">läuft</span>` : ""}
      <div class="muted small">${r.created ? fmtTime(r.created) : ""} · ${s.darts_detected ?? 0} Darts${s.darts_known ? ` · richtig ${fmtPct(s.accuracy)} von ${s.darts_known}` : ""} · ${fmtMB(r.size_bytes || 0)}${r.app_version ? ` · v${esc(r.app_version)}` : ""}</div>
    </div>
    <div class="row">
      <a class="btn sm primary" href="${base}/export.zip" download>⬇ Export</a>
      <button class="btn sm ghost" data-del="${esc(r.id)}" ${r.active ? "disabled" : ""} aria-label="Löschen">🗑</button>
    </div></div>`;
}

function bindList() {
  root.querySelectorAll("[data-del]").forEach((b) => (b.onclick = async () => {
    if (!confirm("Aufnahme endgültig löschen?")) return;
    if (await guard(() => api(`/api/recordings/${encodeURIComponent(b.dataset.del)}`, { method: "DELETE" }), "Gelöscht")) refresh();
  }));
}

// =========================================================================== active recording

function renderHead() {
  const r = rec();
  const el = root.querySelector("[data-head]");
  if (!el || !r) return;
  el.innerHTML = `
    <div><span class="rec-dot"></span><strong>${esc(r.name)}</strong></div>
    <div class="muted small">${fmtDur(Date.now() / 1000 - r.started)} · ${fmtMB(r.size_bytes || 0)}
      ${r.condition ? ` · ${esc(r.condition)}` : ""}${r.image_format === "png" ? " · PNG" : ""}</div>`;
}

function renderActive() {
  const r = rec();
  const s = r.summary || {};
  const cov = s.coverage || {};
  const latest = events.find((e) => e.type === "analysis" && e.kind === "dart");
  const focus = latest && !latest.truth ? latest : null;
  root.innerHTML = `
    <div class="stack">
      <div class="card rec-head"><div data-head></div><button class="btn danger" data-stop>■ Beenden</button></div>
      <div class="card throw-count"><div class="v">${s.darts_detected ?? 0}</div>
        <div>Darts gesehen<div class="muted small">Einfach weiterwerfen, rund 20 reichen. Bestätigen ist nicht nötig.</div></div></div>
      <details class="howto" data-exact ${exactOpen ? "open" : ""}><summary>Genauer Test: Würfe bestätigen und korrigieren (optional)</summary>
      <div class="stack" style="margin-top:12px">
      ${focus ? focusCard(focus) : ""}
      <div class="row action-row">
        <button class="btn big" data-missed>Dart nicht erkannt</button>
        <button class="btn big" data-confirm-all ${s.unconfirmed ? "" : "disabled"}>Alle offenen ✓ (${s.unconfirmed || 0})</button>
      </div>
      <div class="stat-tiles">
        ${tile(s.darts_detected ?? 0, "Darts erkannt")}
        ${tile(fmtPct(s.accuracy), `richtig (von ${s.darts_known || 0})`)}
        ${tile(s.wrong ?? 0, "falsches Feld", s.wrong ? "warn" : "")}
        ${tile(s.missed ?? 0, "nicht erkannt", s.missed ? "warn" : "")}
        ${tile(s.false_alarms ?? 0, "Fehlalarme", s.false_alarms ? "warn" : "")}
        ${tile(s.unconfirmed ?? 0, "noch offen")}
      </div>
      <div class="card">
        <h3>Bedingung <span class="muted small">optional, nur bei wechselndem Licht</span></h3>
        <div class="row cond-chips">
          ${CONDITIONS.map((c) => `<button class="point-chip ${r.condition === c ? "active" : ""}" data-cond="${esc(c)}">${esc(c)}</button>`).join("")}
          ${r.condition && !CONDITIONS.includes(r.condition) ? `<button class="point-chip active" data-cond="${esc(r.condition)}">${esc(r.condition)}</button>` : ""}
        </div>
        <div class="row" style="margin-top:10px">
          <input type="text" data-cond-text maxlength="60" placeholder="Eigene Bedingung" style="flex:1;min-width:160px">
          <button class="btn sm" data-cond-set>Setzen</button>
          <button class="btn sm ghost" data-note>+ Notiz</button>
        </div>
      </div>
      <div class="card">
        <h3>Abdeckung</h3>
        <div class="coverage">${COVERAGE.map(([k, l, goal]) => {
          const v = cov[k] || 0;
          return `<div class="cov ${v >= goal ? "done" : ""}"><span>${l}</span><div class="bar"><i style="width:${Math.min(100, (100 * v) / goal)}%"></i></div><span class="muted small">${v}/${goal}</span></div>`;
        }).join("")}</div>
      </div>
      <div class="card">
        <h3>Ereignisse</h3>
        <div class="ev-list">${events.length ? events.map(eventRow).join("") : `<p class="muted">Noch nichts passiert – werfen!</p>`}</div>
      </div>
      </div></details>
    </div>`;
  root.querySelector("[data-exact]").ontoggle = (ev) => { exactOpen = ev.currentTarget.open; };
  renderHead();
  bindActive();
}

const tile = (v, l, cls = "") => `<div class="tile ${cls}"><div class="v">${v}</div><div class="l">${l}</div></div>`;

function focusCard(e) {
  return `<div class="card focus-card">
    <div class="row spread">
      <div><div class="muted small">Letzter Wurf · ${clock(e.ts)}</div><div class="focus-label">${esc(e.label)}</div>
        <div class="muted small">${e.confidence != null ? `${Math.round(e.confidence * 100)} % sicher` : ""}${e.wire_distance_mm != null ? ` · ${String(e.wire_distance_mm).replace(".", ",")} mm zum Draht` : ""}</div></div>
      <button class="btn sm ghost" data-view="${esc(e.id)}">Bilder</button>
    </div>
    <div class="row action-row" style="margin-top:12px">
      <button class="btn big primary" data-ok="${esc(e.id)}">✓ Richtig</button>
      <button class="btn big" data-fix="${esc(e.id)}">Korrigieren</button>
      <button class="btn big" data-nodart="${esc(e.id)}">Kein Dart</button>
    </div></div>`;
}

function truthBadge(e) {
  const t = e.truth;
  const parts = [];
  if (t) {
    if (!t.dart) parts.push(`<span class="badge warn">Fehlalarm</span>`);
    else if (e.kind === "dart" && t.label === e.label) parts.push(`<span class="badge ok">✓ richtig${t.x != null ? " · genau" : ""}</span>`);
    else if (e.kind === "dart") parts.push(`<span class="badge err">✗ war ${esc(t.label)}</span>`);
    else parts.push(`<span class="badge err">verpasst: ${esc(t.label)}</span>`);
  }
  for (const m of e.missed || []) parts.push(`<span class="badge err">verpasst: ${esc(m.label)}</span>`);
  if (e.late) parts.push(`<span class="badge">nachträglich analysiert</span>`);
  return parts.join(" ");
}

function eventRow(e) {
  if (e.type === "reference") {
    return `<div class="ev muted"><span class="ev-time">${clock(e.ts)}</span><span>Referenzbild (${esc(REASON[e.reason] || e.reason || "")})
      ${e.darts_before ? ` <span class="badge warn">${e.darts_before} Darts nicht als gezogen erkannt</span>` : ""}</span></div>`;
  }
  if (e.type === "condition") return `<div class="ev muted"><span class="ev-time">${clock(e.ts)}</span><span>Bedingung: <b>${esc(e.text || "–")}</b></span></div>`;
  if (e.type === "note") return `<div class="ev muted"><span class="ev-time">${clock(e.ts)}</span><span>📝 ${esc(e.text)}</span></div>`;
  const answered = e.truth || (e.missed || []).length;
  const uids = [e.truth?.uid, ...(e.missed || []).map((m) => m.uid)].filter(Boolean);
  let actions = "";
  if (e.kind === "dart") {
    actions = e.truth ? "" : `<button class="btn sm primary" data-ok="${esc(e.id)}" aria-label="Richtig">✓</button>
      <button class="btn sm" data-fix="${esc(e.id)}">Korrigieren</button><button class="btn sm" data-nodart="${esc(e.id)}">Kein Dart</button>`;
  } else if (["undetected", "disturbance", "none"].includes(e.kind)) {
    actions = answered ? "" : `<button class="btn sm" data-miss-at="${esc(e.id)}">Dart verpasst</button>`;
  }
  if (uids.length) actions += `<button class="btn sm ghost" data-undo="${esc(uids[uids.length - 1])}" aria-label="Rückgängig">↶</button>`;
  return `<div class="ev ${e.kind === "dart" && !e.truth ? "open" : ""}">
    <span class="ev-time">${clock(e.ts)}</span>
    <button class="ev-what" data-view="${esc(e.id)}">${e.kind === "dart" ? `<b>${esc(e.label)}</b>` : esc(KIND[e.kind] || e.kind)}
      ${e.kind === "dart" && e.confidence != null ? `<span class="muted small">${Math.round(e.confidence * 100)} %</span>` : ""}</button>
    <span class="ev-truth">${truthBadge(e)}</span>
    <span class="ev-actions">${actions}</span></div>`;
}

function bindActive() {
  const rid = rec().id;
  const post = (path, body) => api(`/api/recordings/current/${path}`, { method: "POST", body });
  const after = async (p, ok) => { if (await guard(() => p, ok)) refresh(); };
  const q = (sel, fn) => root.querySelectorAll(sel).forEach((b) => (b.onclick = () => fn(b)));

  q("[data-stop]", async () => {
    if (!confirm("Aufnahme beenden?")) return;
    const d = await guard(() => api("/api/recordings/current/stop", { method: "POST" }));
    if (!d) return;
    store.state.recording = null;
    lastSig = "";
    showSummary(d);
    refresh();
  });
  q("[data-ok]", (b) => after(post("truth", { event_id: b.dataset.ok, dart: true })));
  q("[data-nodart]", (b) => after(post("truth", { event_id: b.dataset.nodart, dart: false }), "Als Fehlalarm markiert"));
  q("[data-fix]", async (b) => {
    const hit = await pickHit({ title: "Was wurde wirklich getroffen?", rid, eventId: b.dataset.fix });
    if (hit) after(post("truth", { event_id: b.dataset.fix, dart: true, ...hit }), `Korrigiert: ${hit.label}`);
  });
  q("[data-view]", async (b) => {
    const e = events.find((x) => x.id === b.dataset.view);
    const hit = await pickHit({ title: `${KIND[e?.kind] || "Analyse"} ${e?.label || ""} – Kamerabilder`, rid, eventId: b.dataset.view,
      hint: e?.kind === "dart" ? "Blau = erkannte Position. Spitze antippen und übernehmen, um sie als Wahrheit zu speichern." : "" });
    if (!hit) return;
    if (e?.kind === "dart") after(post("truth", { event_id: e.id, dart: true, ...hit }), `Gespeichert: ${hit.label}`);
    else after(post("missed", { event_id: e.id, ...hit }), `Verpasster Dart gespeichert: ${hit.label}`);
  });
  q("[data-miss-at]", async (b) => {
    const hit = await pickHit({ title: "Welcher Dart wurde verpasst?", rid, eventId: b.dataset.missAt });
    if (hit) after(post("missed", { event_id: b.dataset.missAt, ...hit }), `Verpasster Dart gespeichert: ${hit.label}`);
  });
  q("[data-undo]", (b) => after(api(`/api/recordings/current/entries/${encodeURIComponent(b.dataset.undo)}`, { method: "DELETE" }), "Zurückgenommen"));
  q("[data-confirm-all]", (b) => {
    if (confirm(`${rec().summary?.unconfirmed || 0} offene Darts als richtig bestätigen?`)) after(post("confirm-all"), "Bestätigt");
  });
  q("[data-cond]", (b) => after(post("condition", { text: b.dataset.cond }), `Bedingung: ${b.dataset.cond}`));
  q("[data-cond-set]", () => {
    const t = root.querySelector("[data-cond-text]").value.trim();
    if (t) after(post("condition", { text: t }), `Bedingung: ${t}`);
  });
  q("[data-note]", () => noteDialog());
  q("[data-missed]", async (b) => {
    b.disabled = true;
    b.textContent = "Analysiere…";
    const r = await guard(() => post("capture"));
    b.disabled = false;
    b.textContent = "Dart nicht erkannt";
    if (!r) return;
    const e = r.entry;
    if (e.kind === "dart") {
      toast(`Bei erneuter Analyse erkannt: ${e.label} – bitte bestätigen oder korrigieren`, "warn");
      return refresh();
    }
    const hit = await pickHit({ title: "Welcher Dart wurde nicht erkannt?", rid, eventId: e.id,
      hint: "Die Bilder wurden gerade aufgenommen. Tippe die Spitze des nicht erkannten Darts an – oder wähle das Feld." });
    if (hit) after(post("missed", { event_id: e.id, ...hit }), `Verpasster Dart gespeichert: ${hit.label}`);
    else refresh();
  });
}

function noteDialog() {
  openModal("Notiz", `<textarea data-text rows="4" maxlength="2000" style="width:100%" placeholder="Was ist gerade passiert? z. B. Dart abgeprallt, Licht flackert, Kamera angestoßen"></textarea>
    <div class="row" style="justify-content:flex-end;margin-top:10px"><button class="btn primary" data-save>Speichern</button></div>`, (body, close) => {
    body.querySelector("[data-text]").focus();
    body.querySelector("[data-save]").onclick = async () => {
      const text = body.querySelector("[data-text]").value.trim();
      if (!text) return;
      if (await guard(() => api("/api/recordings/current/note", { method: "POST", body: { text } }), "Notiz gespeichert")) { close(); refresh(); }
    };
  });
}

function showSummary(d) {
  const s = d.summary || {};
  const base = `/api/recordings/${encodeURIComponent(d.id)}`;
  openModal("Aufnahme beendet", `
    <div class="stat-tiles">
      ${tile(s.darts_detected ?? 0, "Darts gesehen")}
      ${s.darts_known ? `${tile(fmtPct(s.accuracy), `richtig (von ${s.darts_known})`)}
      ${tile(s.missed ?? 0, "nicht erkannt")}
      ${tile(s.false_alarms ?? 0, "Fehlalarme")}` : ""}
    </div>
    <p class="muted">${fmtMB(d.size_bytes || 0)} · ${s.analyses ?? 0} Analysen · ${fmtDur(s.duration_s || 0)}</p>
    <div class="row" style="justify-content:flex-end"><a class="btn primary" href="${base}/export.zip" download>⬇ Exportieren</a></div>`);
}
