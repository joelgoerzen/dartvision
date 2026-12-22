// Settings: demo mode, detection tuning, board dimensions.
import { api, esc, guard, store } from "./core.js";
import { setSpec } from "./board.js";

let root;

export function mount(el) { root = el; }
export function update() { /* rendered on show */ }

const DETECTION = [
  ["settle_ms", "Ruhezeit (ms)", "So lange muss das Board still sein, bevor analysiert wird.", 1],
  ["min_diff", "Mindest-Bildunterschied", "Pixel-Helligkeitsdifferenz, ab der eine Änderung zählt. Höher = unempfindlicher gegen Rauschen.", 1],
  ["noise_factor", "Rauschfaktor", "Schwelle = Rauschfaktor × typisches Bildrauschen (wenn größer als Mindestwert).", 0.5],
  ["motion_fraction", "Bewegungsschwelle", "Anteil der Bildfläche, der sich ändern muss, damit Bewegung erkannt wird.", 0.0005],
  ["empty_fraction", "Leeres-Board-Toleranz", "Unterschied zum Referenzbild, unter dem das Board als leer gilt.", 0.0005],
  ["edge_tolerance", "Kanten-Toleranz (px)", "So weit dürfen Drähte und Feldkanten nach dem Ausrichten noch verschoben sein, ohne als Änderung zu zählen.", 0.1],
  ["max_dart_area", "Max. Dartfläche", "Größere Änderungen gelten als Person/Hand.", 0.005],
];
const DETECTION_SWITCHES = [
  ["align_frames", "Verwackeln ausgleichen", "Richtet jedes Bild am leeren Board aus. Jeder Treffer verschiebt Board oder Kamera ein wenig."],
  ["normalize_light", "Lichtausgleich", "Gleicht Helligkeits- und Belichtungsänderungen zwischen zwei Bildern aus."],
  ["shadow_suppression", "Schatten ignorieren", "Erkennt Schatten der Darts auf dem Board (gleiche Stelle in allen Kameras) und blendet sie aus."],
  ["auto_tracking", "Kameras automatisch nachführen", "Prüft bei leerem Board die Lage der Board-Kanten und korrigiert kleine Kamerabewegungen."],
];
const BOARD = [
  ["bull_inner", "Bull (innen) Radius"], ["bull_outer", "Single-Bull Radius"], ["triple_inner", "Triple innen"],
  ["triple_outer", "Triple außen"], ["double_inner", "Double innen"], ["double_outer", "Double außen"],
];

export async function onShow() {
  const s = await guard(() => api("/api/settings"));
  if (!s) return;
  const eng = store.state?.engine || {};
  root.innerHTML = `
    <div class="stack">
      <div class="card settings-list">
        <h2>Allgemein</h2>
        <div class="item"><div>Demo-Modus<div class="desc">Simulierte Kameras und Würfe, um alles ohne Hardware auszuprobieren.</div></div>
          <label class="switch"><input type="checkbox" data-sim ${s.simulation ? "checked" : ""}><span></span></label></div>
        <div class="item"><div>Erkennung pausieren<div class="desc">z. B. beim Umbauen oder Reinigen der Scheibe.</div></div>
          <label class="switch"><input type="checkbox" data-pause ${eng.paused ? "checked" : ""}><span></span></label></div>
        <div class="item"><div>Referenzbild<div class="desc">Aufnahme des leeren Boards. Neu aufnehmen, wenn sich das Licht stark geändert hat.</div></div>
          <button class="btn sm" data-ref>Board ist leer – neu aufnehmen</button></div>
      </div>
      <div class="card settings-list">
        <div class="row spread"><h2 style="margin:0">Erkennung</h2><button class="btn sm ghost" data-reset-det>Standardwerte</button></div>
        ${DETECTION_SWITCHES.map(([k, l, d]) => `<div class="item"><div>${l}<div class="desc">${d}</div></div>
          <label class="switch"><input type="checkbox" data-detb="${k}" ${s.detection[k] ? "checked" : ""}><span></span></label></div>`).join("")}
        ${DETECTION.map(([k, l, d, step]) => `<div class="item"><div>${l}<div class="desc">${d} <span class="muted">(Standard ${s.defaults.detection[k]})</span></div></div>
          <input type="number" step="${step}" data-det="${k}" value="${s.detection[k]}"></div>`).join("")}
        <div class="row" style="justify-content:flex-end;margin-top:10px"><button class="btn primary" data-save-det>Speichern</button></div>
      </div>
      <div class="card settings-list">
        <h2>Board-Maße (mm, Radius bis Drahtmitte)</h2>
        <p class="muted small" style="margin-top:0">Standard ist ein Turnierboard nach WDF-Norm. Nur ändern, wenn deine Scheibe nachgemessen abweicht.</p>
        ${BOARD.map(([k, l]) => `<div class="item"><div>${l}</div><input type="number" step="0.1" data-board="${k}" value="${s.board[k]}"></div>`).join("")}
        <div class="row" style="justify-content:flex-end;margin-top:10px"><button class="btn primary" data-save-board>Speichern</button></div>
      </div>
      <p class="muted small" style="text-align:center">DartVision ${esc(store.state?.version || "")}</p>
    </div>`;

  root.querySelector("[data-sim]").onchange = async (e) => {
    await guard(() => api("/api/settings/simulation", { method: "PUT", body: { on: e.target.checked } }),
      e.target.checked ? "Demo-Modus an" : "Demo-Modus aus");
  };
  root.querySelector("[data-pause]").onchange = (e) => guard(() => api("/api/engine/pause", { method: "POST", body: { on: e.target.checked } }));
  root.querySelector("[data-ref]").onclick = () => guard(() => api("/api/engine/reference", { method: "POST" }), "Referenz wird aufgenommen");
  root.querySelector("[data-save-det]").onclick = () => {
    const values = {};
    root.querySelectorAll("[data-det]").forEach((i) => (values[i.dataset.det] = Number(i.value)));
    root.querySelectorAll("[data-detb]").forEach((i) => (values[i.dataset.detb] = i.checked));
    guard(() => api("/api/settings/detection", { method: "PUT", body: values }), "Gespeichert");
  };
  root.querySelector("[data-reset-det]").onclick = async () => {
    await guard(() => api("/api/settings/detection", { method: "PUT", body: s.defaults.detection }), "Standardwerte gesetzt");
    onShow();
  };
  root.querySelector("[data-save-board]").onclick = async () => {
    const values = {};
    root.querySelectorAll("[data-board]").forEach((i) => (values[i.dataset.board] = Number(i.value)));
    const r = await guard(() => api("/api/settings/board", { method: "PUT", body: values }), "Gespeichert");
    if (r) setSpec(r.board);
  };
}
