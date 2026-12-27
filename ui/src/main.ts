import {
  App,
  applyDocumentTheme,
  applyHostStyleVariables,
} from "@modelcontextprotocol/ext-apps";
import { featureColor, GcodeLayerData, MeshPart, PlateViewer3D } from "./viewer3d";

const app = new App({ name: "vibe-printing", version: "0.1.0" });

const $ = <T extends HTMLElement>(id: string): T => {
  const el = document.getElementById(id);
  if (!el) throw new Error(`Missing element #${id}`);
  return el as T;
};

function esc(v: unknown): string {
  return String(v ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

interface WorkspaceState {
  models: { name: string; path: string; kind: string }[];
  sliced_jobs: { name: string; path: string; filament_type?: string; print_time?: string }[];
  presets: {
    machines: string[];
    processes: string[];
    filaments: string[];
    defaults: Record<string, string>;
  };
  plate_types: string[];
  algorithms: { name: string; kind: string; category?: string; summary: string }[];
  capabilities: {
    orca_available: boolean;
    bambu_available: boolean;
    bambu_connect_available: boolean;
    lan_configured: boolean;
  };
}

let workspace: WorkspaceState | null = null;
let currentModelPath: string | null = null;
let currentSlicedFile: string | null = null;
let currentPreview: any = null;
let currentAnalysis: any = null;
let analysisSeq = 0;
let totalLayers = 0;
let currentLayer = 1;
let playTimer: number | null = null;
let dirtyOverrides = false;
let currentCalJob: any = null;
let currentCalAnalysis: any = null;
let calPreviewKey: string | null = null;
const selectedAlgos = new Set<string>();
const customOverrides: Record<string, unknown> = {};
const layerCache = new Map<string, GcodeLayerData>();

const viewer = new PlateViewer3D($<HTMLCanvasElement>("plate-canvas"));

function showToast(msg: string, isError = false): void {
  const el = $("status-toast");
  el.textContent = msg;
  el.classList.toggle("error", isError);
  el.classList.remove("hidden");
  window.setTimeout(() => el.classList.add("hidden"), isError ? 5500 : 3200);
}

async function callTool<T = any>(name: string, args: Record<string, unknown>): Promise<T> {
  const res = await app.callServerTool({ name, arguments: args });
  const sc = (res as any).structuredContent;
  let payload: any = sc;
  if (payload === undefined && Array.isArray(res.content)) {
    const first = res.content.find((c) => c.type === "text" && "text" in c) as
      | { type: "text"; text: string }
      | undefined;
    if (first) {
      try {
        payload = JSON.parse(first.text);
      } catch {
        payload = { message: first.text };
      }
    }
  }
  if (res.isError) {
    const errText =
      (Array.isArray(res.content) &&
        res.content
          .filter((c): c is { type: "text"; text: string } => c.type === "text")
          .map((c) => c.text)
          .join(" ")) ||
      "Tool call failed";
    throw new Error(errText);
  }
  return payload as T;
}

function populateSelect(el: HTMLSelectElement, items: string[], selected?: string | null): void {
  el.innerHTML = "";
  const list = [...items];
  if (selected && !list.includes(selected)) list.unshift(selected);
  for (const item of list) {
    const opt = document.createElement("option");
    opt.value = item;
    opt.textContent = item;
    el.appendChild(opt);
  }
  if (selected && list.includes(selected)) el.value = selected;
}

const EXCLUSIVE_ALGO_GROUPS: string[][] = [
  ["high_impact", "lightweight_lightning", "spiral_vase", "arachne_structural"],
  ["high_impact", "lightweight_lightning", "spiral_vase", "adaptive_gyroid"],
  ["fuzzy_skin", "fuzzy_skin_grip"],
  ["scarf_seam", "scarf_seam_all"],
];
const SPIRAL_INCOMPATIBLE = new Set<string>([
  "high_impact",
  "lightweight_lightning",
  "arachne_structural",
  "adaptive_gyroid",
  "top_ironing",
  "bricklayers",
  "nonplanar_infill",
  "overhang_printable",
  "scarf_seam",
  "scarf_seam_all",
]);

function renderAlgoChips(): void {
  if (!workspace) return;
  const algoList = $("algo-list");
  algoList.innerHTML = "";
  const groupDefs: { key: string; label: string }[] = [
    { key: "adaptive", label: "Adaptive" },
    { key: "use_case", label: "Use Case" },
    { key: "surface", label: "Surface & Finish" },
    { key: "structural", label: "Structure" },
    { key: "geometry", label: "Geometry" },
    { key: "post_processor", label: "Post-Process" },
  ];
  const byCategory = new Map<string, WorkspaceState["algorithms"]>();
  for (const a of workspace.algorithms) {
    const cat = a.category || a.kind || "surface";
    const bucket = byCategory.get(cat) || [];
    bucket.push(a);
    byCategory.set(cat, bucket);
  }
  const orderedKeys = [
    ...groupDefs.map((g) => g.key),
    ...[...byCategory.keys()].filter((k) => !groupDefs.some((g) => g.key === k)),
  ];
  for (const key of orderedKeys) {
    const items = byCategory.get(key);
    if (!items || items.length === 0) continue;
    const grp = document.createElement("div");
    grp.className = "algo-group";
    const lbl = document.createElement("div");
    lbl.className = "algo-group-label";
    lbl.textContent = groupDefs.find((g) => g.key === key)?.label || key;
    grp.appendChild(lbl);
    const row = document.createElement("div");
    row.className = "algo-grid";
    for (const a of items) {
      const chip = document.createElement("div");
      chip.className = "algo-chip" + (selectedAlgos.has(a.name) ? " selected" : "");
      chip.title = `${a.kind}: ${a.summary}`;
      chip.textContent = a.name;
      chip.onclick = () => {
        if (selectedAlgos.has(a.name)) {
          selectedAlgos.delete(a.name);
        } else {
          if (a.name === "spiral_vase") {
            for (const bad of SPIRAL_INCOMPATIBLE) selectedAlgos.delete(bad);
          } else if (SPIRAL_INCOMPATIBLE.has(a.name)) {
            selectedAlgos.delete("spiral_vase");
          }
          for (const ex of EXCLUSIVE_ALGO_GROUPS) {
            if (ex.includes(a.name)) {
              for (const peer of ex) {
                if (peer !== a.name) selectedAlgos.delete(peer);
              }
            }
          }
          selectedAlgos.add(a.name);
        }
        dirtyOverrides = true;
        renderAlgoChips();
        void refreshPreflightAnalysis();
      };
      row.appendChild(chip);
    }
    grp.appendChild(row);
    algoList.appendChild(grp);
  }
}

function renderWorkspaceControls(): void {
  if (!workspace) return;
  const sourceSel = $<HTMLSelectElement>("source-select");
  sourceSel.innerHTML = "";

  if (workspace.sliced_jobs.length > 0) {
    const grp = document.createElement("optgroup");
    grp.label = "Sliced Jobs (.gcode.3mf)";
    for (const j of workspace.sliced_jobs) {
      const opt = document.createElement("option");
      opt.value = `sliced:${j.path}`;
      const meta = [j.filament_type, j.print_time].filter(Boolean).join(" · ");
      opt.textContent = meta ? `${j.name} (${meta})` : j.name;
      grp.appendChild(opt);
    }
    sourceSel.appendChild(grp);
  }

  if (workspace.models.length > 0) {
    const grp = document.createElement("optgroup");
    grp.label = "Models & Manifests";
    for (const m of workspace.models) {
      const opt = document.createElement("option");
      opt.value = `model:${m.path}`;
      opt.textContent = m.path;
      grp.appendChild(opt);
    }
    sourceSel.appendChild(grp);
  }

  if (currentSlicedFile) sourceSel.value = `sliced:${currentSlicedFile}`;
  else if (currentModelPath) sourceSel.value = `model:${currentModelPath}`;

  const d = workspace.presets.defaults;
  const filSel = $<HTMLSelectElement>("filament-select");
  const procSel = $<HTMLSelectElement>("process-select");
  const machSel = $<HTMLSelectElement>("machine-select");
  const plateSel = $<HTMLSelectElement>("plate-select");
  populateSelect(filSel, workspace.presets.filaments, filSel.value || d.filament);
  populateSelect(procSel, workspace.presets.processes, procSel.value || d.process);
  populateSelect(machSel, workspace.presets.machines, machSel.value || d.machine);
  populateSelect(plateSel, workspace.plate_types, plateSel.value || d.plate_type);

  renderAlgoChips();

  $("open-orca-btn").toggleAttribute("disabled", !workspace.capabilities.orca_available);
  $("open-bambu-btn").classList.toggle("hidden", !workspace.capabilities.bambu_available);
  $("bambu-connect-btn").classList.toggle(
    "hidden",
    !workspace.capabilities.bambu_connect_available || !currentSlicedFile,
  );
  updateAskPrintButton();
}

function updateAskPrintButton(): void {
  const caps = app.getHostCapabilities();
  const canMsg = Boolean(caps?.message && currentSlicedFile);
  $("ask-print-btn").classList.toggle("hidden", !canMsg);
}

function renderCustomOverrideChips(): void {
  const wrap = $("custom-ov-chips");
  wrap.innerHTML = "";
  for (const [k, v] of Object.entries(customOverrides)) {
    const chip = document.createElement("span");
    chip.className = "ov-chip";
    chip.innerHTML = `<code>${esc(k)}=${esc(v)}</code>`;
    const btn = document.createElement("button");
    btn.textContent = "×";
    btn.onclick = () => {
      delete customOverrides[k];
      dirtyOverrides = true;
      renderCustomOverrideChips();
      void refreshPreflightAnalysis();
    };
    chip.appendChild(btn);
    wrap.appendChild(chip);
  }
}

function buildSliceOverrides(): Record<string, unknown> {
  const out: Record<string, unknown> = { ...customOverrides };
  const lh = $<HTMLInputElement>("ov-layer-height").value.trim();
  const wl = $<HTMLInputElement>("ov-wall-loops").value.trim();
  const inf = $<HTMLInputElement>("ov-infill").value.trim();
  const flw = $<HTMLInputElement>("ov-flow").value.trim();
  if (lh) out["layer_height"] = parseFloat(lh);
  if (wl) out["wall_loops"] = parseInt(wl, 10);
  if (inf) out["sparse_infill_density"] = `${parseInt(inf, 10)}%`;
  if (flw) out["filament_max_volumetric_speed"] = parseFloat(flw);
  return out;
}

function renderIntentAndJobTab(): void {
  const panel = $("intent-panel");
  if (!currentPreview) {
    panel.innerHTML = `<div class="info-block">No model or job loaded yet.</div>`;
    return;
  }
  const parts: string[] = [];

  if (currentAnalysis && Array.isArray(currentAnalysis.advisories)) {
    const advs: any[] = currentAnalysis.advisories;
    const suggOv: Record<string, unknown> = currentAnalysis.suggested_overrides || {};
    const hasAuto = Object.keys(suggOv).length > 0;
    const geom = currentAnalysis.geometry || {};
    const archs: string[] = geom.archetypes || [];
    const headerBtn = hasAuto
      ? `<button id="apply-advisories-btn" class="btn-chip" style="float:right">Apply Recommended (${Object.keys(suggOv).length})</button>`
      : "";
    const rows = advs.length > 0
      ? advs
          .map((a) => {
            const deltas = Object.entries(a.recommended_overrides || {})
              .map(([k, v]) => {
                const cur = (a.current_values || {})[k];
                return `${esc(k)}: ${esc(cur ?? "default")} → <strong>${esc(v)}</strong>`;
              })
              .join("<br/>");
            const conflicts = Array.isArray(a.conflicts_with) && a.conflicts_with.length > 0
              ? `<div style="margin-top:3px;color:var(--warn)">Locked: ${esc(a.conflicts_with.join(", "))}</div>`
              : "";
            return `
              <div class="adv-item ${esc(a.severity)}">
                <div><span class="adv-sev">${esc(a.severity)}</span><strong>${esc(a.title)}</strong></div>
                <div style="color:var(--fg-dim);margin-top:2px">${esc(a.reason)}</div>
                ${deltas ? `<div class="adv-delta">${deltas}</div>` : ""}
                ${conflicts}
              </div>
            `;
          })
          .join("")
      : `<div style="color:var(--ok)">No geometry/material issues detected.</div>`;
    const notesList: string[] = Array.isArray(currentAnalysis.notes) ? currentAnalysis.notes : [];
    const notesHtml = notesList.length > 0
      ? `<div style="margin-top:6px;color:var(--fg-dim);font-size:10px">${notesList.map((n) => `• ${esc(n)}`).join("<br/>")}</div>`
      : "";
    parts.push(`
      <div class="info-block">
        ${headerBtn}
        <h4>Preflight Advisories (${advs.length})</h4>
        ${archs.length ? `<div class="kv"><span>Archetypes</span><strong>${esc(archs.join(", "))}</strong></div>` : ""}
        ${geom.total_bottom_contact_area_mm2 != null ? `<div class="kv"><span>Z=0 Contact</span><strong>${esc(geom.total_bottom_contact_area_mm2)} mm² · margin ${esc(geom.min_bed_margin_mm)} mm</strong></div>` : ""}
        ${rows}
        ${notesHtml}
      </div>
    `);
  }

  const sliced = currentPreview.sliced;
  if (sliced) {
    const s = sliced.summary || {};
    if (sliced.thumbnail) {
      parts.push(`<img class="thumb-img" src="${esc(sliced.thumbnail)}" alt="Plate thumbnail" />`);
    }
    parts.push(`
      <div class="info-block">
        <h4>Sliced Output</h4>
        <div class="kv"><span>File</span><strong>${esc(sliced.sliced_file)}</strong></div>
        <div class="kv"><span>Layers / Time</span><strong>${esc(sliced.layer_count)} · ${esc(s.print_time || "-")}</strong></div>
        <div class="kv"><span>Filament</span><strong>${esc(s.filament_type || "-")} (${esc(sliced.filament_grams)} g)</strong></div>
        <div class="kv"><span>Nozzle / Plate</span><strong>${esc(s.nozzle_temp || "-")}°C · ${esc(s.plate_type || "-")}</strong></div>
      </div>
    `);
    const appSet = sliced.applied_settings || {};
    if (Object.keys(appSet).length > 0) {
      const rows = Object.entries(appSet)
        .map(([k, v]) => `<div class="kv"><span>${esc(k)}</span><strong>${esc(v)}</strong></div>`)
        .join("");
      parts.push(`<div class="info-block"><h4>Active G-code Header Settings</h4>${rows}</div>`);
    }
  }

  const intent = currentPreview.intent;
  if (intent) {
    const raw = intent.raw || {};
    const tol = raw.tolerances || raw.cad_tolerances || {};
    const notes: string[] = intent.resolved_notes || [];
    const noteHtml = notes.map((n) => `<div>• ${esc(n)}</div>`).join("");
    const bodies = Array.isArray(raw.part?.bodies)
      ? raw.part.bodies.map((b: any) => `${esc(b.name)} (${esc(b.role)})`).join(", ")
      : "";
    const recs = Array.isArray(intent.recommended_materials)
      ? intent.recommended_materials.map((r: any) => esc(r.family)).join(", ")
      : "";
    const excs = Array.isArray(intent.excluded_materials)
      ? intent.excluded_materials.map((e: any) => `${esc(e.family)} (${esc(e.strength)})`).join(", ")
      : "";
    const postSteps = Array.isArray(raw.post_processing)
      ? raw.post_processing.map((p: any) => `${esc(p.kind)}${p.z_mm != null ? ` @ Z=${esc(p.z_mm)}mm` : ""}: ${esc(p.description)}`).join("<br/>")
      : "";
    parts.push(`
      <div class="info-block">
        <h4>CAD Intent (${esc(intent.origin)})</h4>
        <div class="kv"><span>Kind</span><strong>${esc(intent.kind)}</strong></div>
        <div class="kv"><span>Baked Tolerances</span><strong>${esc(tol.profile_name || tol.profile || tol.baked_in || "yes")}</strong></div>
        ${tol.xy_compensation_policy ? `<div class="kv"><span>XY Policy</span><strong>${esc(tol.xy_compensation_policy)}</strong></div>` : ""}
        ${tol.elephant_foot_relief_modeled !== undefined ? `<div class="kv"><span>Elephant Relief</span><strong>${esc(tol.elephant_foot_relief_modeled)}</strong></div>` : ""}
        ${bodies ? `<div class="kv"><span>Bodies</span><strong>${bodies}</strong></div>` : ""}
        ${recs ? `<div class="kv"><span>Recommended</span><strong>${recs}</strong></div>` : ""}
        ${excs ? `<div class="kv"><span>Excluded</span><strong style="color:var(--warn)">${excs}</strong></div>` : ""}
        ${postSteps ? `<div style="margin-top:6px"><strong>Post-processing:</strong><br/>${postSteps}</div>` : ""}
        ${noteHtml ? `<div style="margin-top:6px;color:var(--fg-dim)">${noteHtml}</div>` : ""}
      </div>
    `);
  }

  if (Array.isArray(currentPreview.meshes) && currentPreview.meshes.length > 0) {
    const bodyRows = currentPreview.meshes
      .map(
        (m: MeshPart) =>
          `<div class="kv"><span><span class="legend-swatch" style="display:inline-block;background:${esc(m.color)}"></span> ${esc(m.name)}</span><strong>${esc(m.original_triangles)} tris</strong></div>`,
      )
      .join("");
    parts.push(`<div class="info-block"><h4>Mesh Parts</h4>${bodyRows}</div>`);
  }

  panel.innerHTML = parts.join("");
  const applyBtn = document.getElementById("apply-advisories-btn");
  if (applyBtn) {
    applyBtn.addEventListener("click", () => applySuggestedAdvisories());
  }
}

function applySuggestedAdvisories(): void {
  const suggOv: Record<string, unknown> = currentAnalysis?.suggested_overrides || {};
  const keys = Object.keys(suggOv);
  if (!keys.length) return;
  for (const [k, v] of Object.entries(suggOv)) {
    customOverrides[k] = v;
  }
  dirtyOverrides = true;
  renderCustomOverrideChips();
  showToast(`Applied ${keys.length} recommended override${keys.length === 1 ? "" : "s"}`);
  void refreshPreflightAnalysis();
}

function renderPreflightBannerAndBadge(): void {
  const badge = $("advisory-badge");
  const banner = $("preflight-banner");
  const advs: any[] = currentAnalysis?.advisories || [];
  if (!advs.length) {
    badge.classList.add("hidden");
    banner.classList.add("hidden");
    return;
  }
  const critCount = advs.filter((a) => a.severity === "critical").length;
  const warnCount = advs.filter((a) => a.severity === "warning").length;
  const suggCount = Object.keys(currentAnalysis?.suggested_overrides || {}).length;

  badge.textContent = critCount > 0
    ? `${critCount} Critical`
    : warnCount > 0
      ? `${warnCount} Advisory`
      : `${advs.length} Tip`;
  badge.className = "badge " + (critCount > 0 ? "badge-crit" : "badge-warn");
  badge.classList.remove("hidden");

  const summary = critCount > 0
    ? `${critCount} critical issue${critCount === 1 ? "" : "s"} (${esc(advs[0].title)})`
    : `${advs.length} preflight suggestion${advs.length === 1 ? "" : "s"}`;
  banner.className = "preflight-banner" + (critCount > 0 ? " crit" : "");
  banner.innerHTML = `
    <span>${summary}</span>
    <span style="display:flex;gap:4px">
      ${suggCount > 0 ? `<button id="banner-apply-btn" class="btn-chip">Apply (${suggCount})</button>` : ""}
      <button id="banner-view-btn" class="btn-chip">Inspect</button>
    </span>
  `;
  banner.classList.remove("hidden");
  document.getElementById("banner-apply-btn")?.addEventListener("click", () => applySuggestedAdvisories());
  document.getElementById("banner-view-btn")?.addEventListener("click", () => {
    document.querySelector<HTMLButtonElement>('.tab[data-tab="intent"]')?.click();
  });
}

async function refreshPreflightAnalysis(): Promise<void> {
  const target = currentModelPath || (currentPreview?.model_path as string | undefined) || currentSlicedFile;
  if (!target) {
    currentAnalysis = null;
    renderPreflightBannerAndBadge();
    return;
  }
  const seq = ++analysisSeq;
  try {
    const rep = await callTool<any>("app_analyze_model", {
      model_path: target,
      filament: $<HTMLSelectElement>("filament-select").value || null,
      process: $<HTMLSelectElement>("process-select").value || null,
      machine: $<HTMLSelectElement>("machine-select").value || null,
      plate_type: $<HTMLSelectElement>("plate-select").value || null,
      overrides: buildSliceOverrides(),
      algorithms: Array.from(selectedAlgos),
      override_intent: $<HTMLInputElement>("override-intent-toggle").checked,
    });
    if (seq !== analysisSeq) return;
    currentAnalysis = rep;
    renderPreflightBannerAndBadge();
    renderIntentAndJobTab();
  } catch {
    if (seq !== analysisSeq) return;
    currentAnalysis = null;
    renderPreflightBannerAndBadge();
  }
}

function renderHud(): void {
  const hud = $("hud-overlay");
  if (!currentPreview) {
    hud.classList.add("hidden");
    return;
  }
  const bb = currentPreview.bbox_mm;
  const dims = bb
    ? `${(bb.x_max - bb.x_min).toFixed(1)} × ${(bb.y_max - bb.y_min).toFixed(1)} × ${(bb.z_max - bb.z_min).toFixed(1)} mm`
    : "-";
  const sliced = currentPreview.sliced;
  const lines = [
    `<strong>${esc((currentPreview.geometry_file || "").split("/").pop())}</strong>`,
    `Size: ${esc(dims)}`,
  ];
  if (sliced) {
    lines.push(
      `Sliced: ${esc(sliced.layer_count)} layers · ${esc(sliced.summary?.print_time || "-")} · ${esc(sliced.filament_grams)} g`,
    );
  }
  hud.innerHTML = lines.join("<br/>");
  hud.classList.remove("hidden");
}

async function fetchLayerCached(slicedFile: string, layerNum: number): Promise<GcodeLayerData> {
  const key = `${slicedFile}#${layerNum}`;
  const cached = layerCache.get(key);
  if (cached) return cached;
  const data = await callTool<GcodeLayerData>("app_get_gcode_layer", {
    sliced_file: slicedFile,
    layer: layerNum,
  });
  layerCache.set(key, data);
  return data;
}

async function showLayer(layerNum: number): Promise<void> {
  if (!currentSlicedFile || totalLayers < 1) return;
  currentLayer = Math.max(1, Math.min(totalLayers, layerNum));
  $<HTMLInputElement>("layer-slider").value = String(currentLayer);

  const stack = $<HTMLInputElement>("stack-toggle").checked;
  const targets = stack
    ? [currentLayer - 2, currentLayer - 1, currentLayer].filter((n) => n >= 1)
    : [currentLayer];

  try {
    const loaded = await Promise.all(targets.map((n) => fetchLayerCached(currentSlicedFile!, n)));
    viewer.setLayers(loaded);
    const active = loaded[loaded.length - 1];
    $("layer-readout").textContent = `L${active.layer} / ${totalLayers} · Z ${active.z_mm.toFixed(2)} mm`;
    const legend = $("feature-legend");
    legend.innerHTML = Object.keys(active.features)
      .filter((k) => k !== "Travel")
      .slice(0, 6)
      .map(
        (k) =>
          `<span class="legend-item"><span class="legend-swatch" style="background:${esc(featureColor(k))}"></span>${esc(k)}</span>`,
      )
      .join("");
  } catch (err) {
    showToast(`Layer load error: ${(err as Error).message}`, true);
  }
}

async function loadPreview(opts: {
  modelPath?: string | null;
  slicedFile?: string | null;
  layer?: number | null;
  resetSelection?: boolean;
}): Promise<void> {
  currentModelPath = opts.modelPath ?? null;
  currentSlicedFile = opts.slicedFile ?? null;
  if (opts.resetSelection) {
    selectedAlgos.clear();
    for (const k of Object.keys(customOverrides)) delete customOverrides[k];
    for (const id of ["ov-layer-height", "ov-wall-loops", "ov-infill", "ov-flow"]) {
      $<HTMLInputElement>(id).value = "";
    }
    $<HTMLInputElement>("arrange-toggle").checked = true;
    $<HTMLInputElement>("override-intent-toggle").checked = false;
    renderCustomOverrideChips();
    renderAlgoChips();
  }
  dirtyOverrides = false;
  stopPlay();

  if (!currentModelPath && !currentSlicedFile) {
    $("empty-state").classList.remove("hidden");
    $("layer-bar").classList.add("hidden");
    viewer.setMeshes([]);
    viewer.setLayers([]);
    return;
  }
  $("empty-state").classList.add("hidden");

  try {
    const prev = await callTool<any>("app_inspect_model", {
      model_path: currentModelPath,
      sliced_file: currentSlicedFile,
      max_tris: 7500,
    });
    currentPreview = prev;
    if (prev.model_path) currentModelPath = prev.model_path;
    if (prev.sliced?.sliced_file) currentSlicedFile = prev.sliced.sliced_file;
    viewer.setMeshes(prev.meshes || [], true);

    const badge = $("intent-badge");
    const overrideWrap = $("override-intent-wrap");
    if (prev.intent) {
      badge.textContent = prev.intent.kind === "manufacturing_intent" ? "ManufacturingIntent" : "PrintManifest";
      badge.classList.remove("hidden");
      overrideWrap.classList.remove("hidden");
    } else {
      badge.classList.add("hidden");
      overrideWrap.classList.add("hidden");
      $<HTMLInputElement>("override-intent-toggle").checked = false;
    }

    if (prev.sliced && prev.sliced.layer_count > 0) {
      totalLayers = prev.sliced.layer_count;
      const slider = $<HTMLInputElement>("layer-slider");
      slider.max = String(totalLayers);
      $("layer-bar").classList.remove("hidden");
      const initialLayer = opts.layer ?? Math.min(totalLayers, Math.max(1, Math.ceil(totalLayers * 0.45)));
      await showLayer(initialLayer);
    } else {
      totalLayers = 0;
      viewer.setLayers([]);
      $("layer-bar").classList.add("hidden");
    }

    renderHud();
    renderIntentAndJobTab();
    renderWorkspaceControls();
    // Sync UI preset/plate/arrange controls to designer metadata when loaded without override_intent
    if (prev.intent && !$<HTMLInputElement>("override-intent-toggle").checked && workspace) {
      if (prev.intent.filament) populateSelect($<HTMLSelectElement>("filament-select"), workspace.presets.filaments, prev.intent.filament);
      if (prev.intent.process) populateSelect($<HTMLSelectElement>("process-select"), workspace.presets.processes, prev.intent.process);
      if (prev.intent.machine) populateSelect($<HTMLSelectElement>("machine-select"), workspace.presets.machines, prev.intent.machine);
      if (prev.intent.plate_type) populateSelect($<HTMLSelectElement>("plate-select"), workspace.plate_types, prev.intent.plate_type);
      if (typeof prev.intent.arrange === "boolean") {
        $<HTMLInputElement>("arrange-toggle").checked = prev.intent.arrange;
      }
    }
    void refreshPreflightAnalysis();
  } catch (err) {
    showToast(`Failed to inspect geometry: ${(err as Error).message}`, true);
  }
}

async function refreshWorkspace(): Promise<void> {
  workspace = await callTool<WorkspaceState>("app_workspace_overview", {});
  renderWorkspaceControls();
}

function stopPlay(): void {
  if (playTimer !== null) {
    window.clearInterval(playTimer);
    playTimer = null;
  }
  $("play-btn").textContent = "▶";
}

async function handleRunSlice(): Promise<void> {
  const modelTarget = currentModelPath || (currentPreview?.model_path as string | undefined) || currentSlicedFile;
  if (!modelTarget) {
    showToast("Pick a model first.", true);
    return;
  }
  const sliceBtn = $<HTMLButtonElement>("slice-btn");
  sliceBtn.disabled = true;
  sliceBtn.textContent = "Slicing…";
  try {
    const res = await callTool<any>("app_run_slice", {
      model_path: modelTarget,
      filament: $<HTMLSelectElement>("filament-select").value || null,
      process: $<HTMLSelectElement>("process-select").value || null,
      machine: $<HTMLSelectElement>("machine-select").value || null,
      plate_type: $<HTMLSelectElement>("plate-select").value || null,
      overrides: buildSliceOverrides(),
      algorithms: Array.from(selectedAlgos),
      arrange: $<HTMLInputElement>("arrange-toggle").checked,
      override_intent: $<HTMLInputElement>("override-intent-toggle").checked,
    });
    await refreshWorkspace();
    const rel = res.sliced_file as string;
    await loadPreview({ modelPath: currentModelPath, slicedFile: rel, layer: 1 });
    showToast(`Sliced ${res.layers} layers · ${res.print_time} · ${res.filament_grams} g`);
  } catch (err) {
    showToast(`Slice failed: ${(err as Error).message}`, true);
  } finally {
    sliceBtn.disabled = false;
    sliceBtn.textContent = "Slice (Orca)";
  }
}

async function handleOpenDesktop(engine: "orca" | "bambu"): Promise<void> {
  const label = engine === "orca" ? "OrcaSlicer" : "Bambu Studio";
  showToast(`Opening ${label}…`);
  try {
    const canReuseSliced = Boolean(currentSlicedFile && !dirtyOverrides);
    const args: Record<string, unknown> = { engine };
    if (canReuseSliced) {
      args.file_path = currentSlicedFile;
    } else if (currentModelPath || currentPreview?.model_path) {
      args.model_path = currentModelPath || currentPreview?.model_path;
      args.filament = $<HTMLSelectElement>("filament-select").value || null;
      args.process = $<HTMLSelectElement>("process-select").value || null;
      args.machine = $<HTMLSelectElement>("machine-select").value || null;
      args.plate_type = $<HTMLSelectElement>("plate-select").value || null;
      args.overrides = buildSliceOverrides();
      args.algorithms = Array.from(selectedAlgos);
      args.arrange = $<HTMLInputElement>("arrange-toggle").checked;
      args.override_intent = $<HTMLInputElement>("override-intent-toggle").checked;
    } else if (currentSlicedFile) {
      args.file_path = currentSlicedFile;
    }
    const res = await callTool<any>("open_in_slicer", args);
    showToast(`${label} launched (${(res.file as string).split(/[\\/]/).pop()})`);
  } catch (err) {
    showToast(`${label} open failed: ${(err as Error).message}`, true);
  }
}

function wireEvents(): void {
  $("refresh-btn").addEventListener("click", () => void refreshWorkspace());
  $("slice-btn").addEventListener("click", () => void handleRunSlice());
  $("open-orca-btn").addEventListener("click", () => void handleOpenDesktop("orca"));
  $("open-bambu-btn").addEventListener("click", () => void handleOpenDesktop("bambu"));
  $("bambu-connect-btn").addEventListener("click", async () => {
    if (!currentSlicedFile) return;
    try {
      await callTool("send_to_bambu_connect", { sliced_file: currentSlicedFile });
      showToast("Opened in Bambu Connect");
    } catch (err) {
      showToast(`Bambu Connect failed: ${(err as Error).message}`, true);
    }
  });

  $("ask-print-btn").addEventListener("click", async () => {
    if (!currentSlicedFile) return;
    const s = currentPreview?.sliced?.summary || {};
    await app.sendMessage({
      role: "user",
      content: [
        {
          type: "text",
          text: `Check the AMS slots and confirm starting print for \`${currentSlicedFile}\` (${s.filament_type || "unknown"}, ${s.print_time || "-"}).`,
        },
      ],
    });
    showToast("Sent print request to chat");
  });

  $<HTMLSelectElement>("source-select").addEventListener("change", (e) => {
    const val = (e.target as HTMLSelectElement).value;
    currentCalJob = null;
    currentCalAnalysis = null;
    calPreviewKey = null;
    $<HTMLButtonElement>("cal-apply-btn").disabled = true;
    if (val.startsWith("sliced:")) {
      void loadPreview({ slicedFile: val.slice(7), resetSelection: true });
    } else if (val.startsWith("model:")) {
      void loadPreview({ modelPath: val.slice(6), resetSelection: true });
    }
  });

  for (const id of ["filament-select", "process-select", "machine-select", "plate-select", "ov-layer-height", "ov-wall-loops", "ov-infill", "ov-flow", "arrange-toggle", "override-intent-toggle"]) {
    $(id).addEventListener("change", () => {
      dirtyOverrides = true;
      void refreshPreflightAnalysis();
    });
  }

  $("advisory-badge").addEventListener("click", () => {
    document.querySelector<HTMLButtonElement>('.tab[data-tab="intent"]')?.click();
  });

  $("view-mode-group").querySelectorAll("button").forEach((btn) => {
    btn.addEventListener("click", () => {
      $("view-mode-group").querySelectorAll("button").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      viewer.setViewMode((btn.dataset.mode as any) || "auto");
    });
  });

  document.querySelectorAll<HTMLButtonElement>("[data-cam]").forEach((btn) => {
    btn.addEventListener("click", () => viewer.setCameraPreset((btn.dataset.cam as any) || "iso"));
  });

  $("travel-toggle").addEventListener("change", (e) => {
    viewer.setShowTravel((e.target as HTMLInputElement).checked);
  });
  $("stack-toggle").addEventListener("change", () => void showLayer(currentLayer));

  $("layer-slider").addEventListener("input", (e) => {
    void showLayer(parseInt((e.target as HTMLInputElement).value, 10));
  });
  $("layer-prev").addEventListener("click", () => void showLayer(currentLayer - 1));
  $("layer-next").addEventListener("click", () => void showLayer(currentLayer + 1));
  $("play-btn").addEventListener("click", () => {
    if (playTimer !== null) {
      stopPlay();
      return;
    }
    $("play-btn").textContent = "❚❚";
    playTimer = window.setInterval(() => {
      const next = currentLayer >= totalLayers ? 1 : currentLayer + 1;
      void showLayer(next);
    }, 220);
  });

  document.querySelectorAll<HTMLButtonElement>(".tab").forEach((tab) => {
    tab.addEventListener("click", () => {
      document.querySelectorAll(".tab").forEach((t) => t.classList.remove("active"));
      document.querySelectorAll(".tab-body").forEach((b) => b.classList.remove("active"));
      tab.classList.add("active");
      const name = tab.dataset.tab;
      $(`tab-${name}`).classList.add("active");
    });
  });

  $("add-ov-btn").addEventListener("click", () => {
    const k = $<HTMLInputElement>("custom-key").value.trim();
    const rawV = $<HTMLInputElement>("custom-val").value.trim();
    if (!k) return;
    let parsed: unknown = rawV;
    try {
      parsed = JSON.parse(rawV);
    } catch {
      parsed = rawV;
    }
    customOverrides[k] = parsed;
    $<HTMLInputElement>("custom-key").value = "";
    $<HTMLInputElement>("custom-val").value = "";
    dirtyOverrides = true;
    renderCustomOverrideChips();
    void refreshPreflightAnalysis();
  });

  let searchDebounce: number | null = null;
  $("settings-search-input").addEventListener("input", (e) => {
    const q = (e.target as HTMLInputElement).value.trim();
    if (searchDebounce) window.clearTimeout(searchDebounce);
    searchDebounce = window.setTimeout(async () => {
      const res = await callTool<{ key: string; default: string }[]>("app_search_settings", {
        query: q,
        limit: 40,
      });
      const box = $("settings-search-results");
      box.innerHTML = "";
      const list = Array.isArray(res) ? res : ((res as any).result ?? []);
      for (const hit of list) {
        const row = document.createElement("div");
        row.className = "search-hit";
        row.innerHTML = `<code>${esc(hit.key)}</code><span>${esc(hit.default)}</span>`;
        row.onclick = () => {
          $<HTMLInputElement>("custom-key").value = hit.key;
          $<HTMLInputElement>("custom-val").value = String(hit.default ?? "");
          document.querySelector<HTMLButtonElement>('.tab[data-tab="slice"]')?.click();
          $<HTMLInputElement>("custom-val").focus();
        };
        box.appendChild(row);
      }
    }, 180);
  });

  function resetCalPreview(): void {
    calPreviewKey = null;
    $<HTMLButtonElement>("cal-apply-btn").disabled = true;
  }

  for (const id of ["cal-apply-flow", "cal-apply-pa", "cal-new-preset", "filament-select"]) {
    $(id).addEventListener("input", resetCalPreview);
    $(id).addEventListener("change", resetCalPreview);
  }

  $("cal-gen-btn").addEventListener("click", async () => {
    const filament = $<HTMLSelectElement>("filament-select").value;
    if (!filament) {
      showToast("Select a filament preset first", true);
      return;
    }
    const btn = $<HTMLButtonElement>("cal-gen-btn");
    btn.disabled = true;
    showToast("Generating calibration plate…");
    try {
      const kStartRaw = parseFloat($<HTMLInputElement>("cal-k-start").value);
      const kEndRaw = parseFloat($<HTMLInputElement>("cal-k-end").value);
      const kStepRaw = parseFloat($<HTMLInputElement>("cal-k-step").value);
      const res = await callTool<any>("app_generate_calibration_job", {
        filament,
        mode: $<HTMLSelectElement>("cal-mode").value,
        pass_type: $<HTMLSelectElement>("cal-pass").value,
        process: $<HTMLSelectElement>("process-select").value || undefined,
        machine: $<HTMLSelectElement>("machine-select").value || undefined,
        plate_type: $<HTMLSelectElement>("plate-select").value || "Textured PEI Plate",
        k_start: Number.isFinite(kStartRaw) ? kStartRaw : 0.0,
        k_end: Number.isFinite(kEndRaw) ? kEndRaw : 0.08,
        k_step: Number.isFinite(kStepRaw) ? kStepRaw : 0.01,
      });
      currentCalJob = res;
      const box = $("cal-job-status");
      box.classList.remove("hidden");
      box.innerHTML =
        `<h4>Plate Ready · ${esc(res.calibration_id)}</h4>` +
        `<div class="kv"><span>Mode</span><strong>${esc(res.mode)} (${esc(res.generation_mode)})</strong></div>` +
        `<div class="kv"><span>Flow Chips</span><strong>${esc((res.flow_chips || []).length)}</strong></div>` +
        `<div class="kv"><span>PA Chevrons</span><strong>${esc((res.pa_chevrons || []).length)}</strong></div>` +
        `<div class="kv"><span>Est. Time / Mass</span><strong>${esc(res.print_time || "-")} · ${esc(res.filament_grams ?? "-")} g</strong></div>`;
      if (res.sliced_file) {
        await refreshWorkspace();
        await loadPreview({ modelPath: res.model_3mf_path || null, slicedFile: res.sliced_file, layer: 1 });
      }
      showToast("Calibration plate ready");
    } catch (err: any) {
      showToast(err?.message || "Calibration generation failed", true);
    } finally {
      btn.disabled = false;
    }
  });

  $("cal-analyze-btn").addEventListener("click", async () => {
    const target = currentCalJob?.sliced_file || currentSlicedFile;
    if (!target) {
      showToast("Generate or select a calibration .gcode.3mf first", true);
      return;
    }
    const src = $<HTMLSelectElement>("cal-source").value;
    const rawInput = $<HTMLInputElement>("cal-img-input").value.trim();
    const args: Record<string, unknown> = {
      sliced_file: target,
      camera_source: src,
      ensure_light: true,
    };
    if (src === "http" || (src === "auto" && /^https?:\/\//i.test(rawInput))) {
      if (rawInput) args.camera_url = rawInput;
    } else if (rawInput) {
      args.image_path = rawInput;
    }

    const btn = $<HTMLButtonElement>("cal-analyze-btn");
    btn.disabled = true;
    showToast("Capturing & scoring calibration plate…");
    try {
      const res = await callTool<any>("app_analyze_calibration_capture", args);
      currentCalAnalysis = res;
      const rec = res.cv_recommendation || {};
      if (rec.recommended_flow_ratio != null) {
        $<HTMLInputElement>("cal-apply-flow").value = String(rec.recommended_flow_ratio);
      }
      if (rec.recommended_pressure_advance != null) {
        $<HTMLInputElement>("cal-apply-pa").value = String(rec.recommended_pressure_advance);
      }
      resetCalPreview();
      const box = $("cal-analysis-out");
      box.classList.remove("hidden");
      const warnHtml = (res.warnings || []).map((w: string) => `<div class="cal-warn">⚠ ${esc(w)}</div>`).join("");
      box.innerHTML =
        `<h4>Vision Score (${esc(res.capture?.source || src)})</h4>` +
        `<div class="kv"><span>CV Flow Ratio</span><strong>${esc(rec.recommended_flow_ratio ?? "-")} (${esc(rec.flow_confidence ?? "-")})</strong></div>` +
        `<div class="kv"><span>CV PA K-Factor</span><strong>${esc(rec.recommended_pressure_advance ?? "-")} (${esc(rec.pa_confidence ?? "-")})</strong></div>` +
        `<div class="kv"><span>Contact Sheet</span><strong>${esc(res.contact_sheet_path || "-")}</strong></div>` +
        warnHtml;
      showToast("Calibration analysis complete — review diff before applying");
    } catch (err: any) {
      showToast(err?.message || "Calibration analysis failed", true);
    } finally {
      btn.disabled = false;
    }
  });

  async function runCalApply(dryRun: boolean): Promise<void> {
    const filament = $<HTMLSelectElement>("filament-select").value;
    if (!filament) {
      showToast("Select a filament preset first", true);
      return;
    }
    const flowStr = $<HTMLInputElement>("cal-apply-flow").value.trim();
    const paStr = $<HTMLInputElement>("cal-apply-pa").value.trim();
    const newPreset = $<HTMLInputElement>("cal-new-preset").value.trim();
    const flowVal = flowStr ? parseFloat(flowStr) : undefined;
    const paVal = paStr ? parseFloat(paStr) : undefined;
    if ((flowVal !== undefined && !Number.isFinite(flowVal)) || (paVal !== undefined && !Number.isFinite(paVal))) {
      showToast("Flow Ratio and PA K-Factor must be valid finite numbers", true);
      return;
    }
    if (flowVal === undefined && paVal === undefined) {
      showToast("Enter a Flow Ratio and/or PA K-Factor first", true);
      return;
    }
    const key = JSON.stringify({ filament, flowVal, paVal, newPreset });
    if (!dryRun && calPreviewKey !== key) {
      showToast("Click Preview Diff first to verify exact changes", true);
      return;
    }
    const prevBtn = $<HTMLButtonElement>("cal-preview-btn");
    const appBtn = $<HTMLButtonElement>("cal-apply-btn");
    prevBtn.disabled = true;
    appBtn.disabled = true;
    try {
      const nozzle =
        currentCalJob?.nozzle_diameter_mm ??
        currentCalAnalysis?.cv_recommendation?.nozzle_diameter_mm ??
        "0.4";
      const res = await callTool<any>("app_apply_calibration_result", {
        filament_preset: filament,
        flow_ratio: flowVal,
        pressure_advance: paVal,
        new_preset_name: newPreset || undefined,
        nozzle_diameter: String(nozzle),
        sensor: currentCalAnalysis?.capture?.sensor_id || "vision_camera",
        confidence:
          currentCalAnalysis?.cv_recommendation?.flow_confidence ??
          currentCalAnalysis?.cv_recommendation?.pa_confidence ??
          undefined,
        calibration_id: currentCalJob?.calibration_id || currentCalAnalysis?.calibration_id || undefined,
        contact_sheet_path: currentCalAnalysis?.contact_sheet_path || undefined,
        dry_run: dryRun,
        user_confirmed: !dryRun,
      });
      const box = $("cal-apply-out");
      box.classList.remove("hidden");
      const diff = res.diff || {};
      const rows = Object.entries(diff)
        .map(([k, v]: [string, any]) => `<div class="kv"><span>${esc(k)}</span><strong>${esc(v.before)} → ${esc(v.after)}</strong></div>`)
        .join("");
      const warns = (res.warnings || []).map((w: string) => `<div class="cal-warn">⚠ ${esc(w)}</div>`).join("");
      box.innerHTML =
        `<h4>${dryRun ? "Preview Diff" : "Applied"} · ${esc(res.target_preset)}</h4>` +
        `<div class="kv"><span>Action</span><strong>${esc(res.action)}</strong></div>` +
        rows +
        warns;
      if (dryRun) {
        calPreviewKey = key;
        appBtn.disabled = false;
        showToast("Diff preview ready — click Confirm & Apply to save");
      } else {
        resetCalPreview();
        await refreshWorkspace();
        showToast(`Saved calibration to ${res.target_preset}`);
      }
    } finally {
      prevBtn.disabled = false;
      appBtn.disabled = calPreviewKey !== key;
    }
  }

  $("cal-preview-btn").addEventListener("click", async () => {
    try {
      await runCalApply(true);
    } catch (err: any) {
      showToast(err?.message || "Preview failed", true);
    }
  });

  $("cal-apply-btn").addEventListener("click", async () => {
    try {
      await runCalApply(false);
    } catch (err: any) {
      showToast(err?.message || "Apply failed", true);
    }
  });
}

// Register MCP App lifecycle handlers BEFORE connect()
app.ontoolinput = ({ arguments: args }) => {
  if (args && (args.model_path || args.sliced_file)) {
    showToast(`Loading ${(args.sliced_file || args.model_path) as string}…`);
  }
};

app.ontoolresult = async (result) => {
  const sc = (result as any).structuredContent || {};
  if (sc.view === "slicer_ui" && sc.workspace) {
    workspace = sc.workspace;
    renderWorkspaceControls();
    const sel = sc.selected || {};
    const changedTarget =
      (sel.model_path ?? null) !== currentModelPath ||
      (sel.sliced_file ?? null) !== currentSlicedFile;
    await loadPreview({
      modelPath: sel.model_path,
      slicedFile: sel.sliced_file,
      layer: sel.layer,
      resetSelection: changedTarget,
    });
    return;
  }
  // Inline result from slice_model or generate_calibration_job
  if (sc.sliced_file) {
    if (sc.calibration_id) {
      currentCalJob = sc;
      currentCalAnalysis = null;
      calPreviewKey = null;
      $<HTMLButtonElement>("cal-apply-btn").disabled = true;
    }
    if (!workspace) await refreshWorkspace();
    await loadPreview({
      modelPath: sc.model || sc.model_3mf_path || null,
      slicedFile: sc.sliced_file,
      layer: 1,
    });
  }
};

app.ontoolcancelled = () => {
  showToast("Slicer tool cancelled", true);
};

app.onhostcontextchanged = (ctx) => {
  if (ctx.theme) applyDocumentTheme(ctx.theme);
  if (ctx.styles?.variables) applyHostStyleVariables(ctx.styles.variables);
};

wireEvents();

async function boot(): Promise<void> {
  await app.connect();
  const ctx = app.getHostContext();
  if (ctx?.theme) applyDocumentTheme(ctx.theme);
  if (ctx?.styles?.variables) applyHostStyleVariables(ctx.styles.variables);

  if (!workspace) {
    try {
      await refreshWorkspace();
      if (!currentModelPath && !currentSlicedFile && workspace) {
        if (workspace.sliced_jobs.length > 0) {
          await loadPreview({ slicedFile: workspace.sliced_jobs[0].path, layer: 1 });
        } else if (workspace.models.length > 0) {
          await loadPreview({ modelPath: workspace.models[0].path });
        }
      }
    } catch {
      // Wait for tool result
    }
  }
}

void boot();
