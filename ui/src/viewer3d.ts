export interface MeshPart {
  name: string;
  color: string;
  original_triangles: number;
  bbox_mm: {
    x_min: number;
    x_max: number;
    y_min: number;
    y_max: number;
    z_min: number;
    z_max: number;
  };
  tris: number[];
}

export interface GcodeLayerData {
  layer: number;
  total_layers: number;
  z_mm: number;
  features: Record<string, number[]>;
}

const FEATURE_COLORS: Record<string, string> = {
  "Outer wall": "#f97316",
  "Inner wall": "#eab308",
  "Overhang wall": "#ec4899",
  "Top surface": "#ef4444",
  "Bottom surface": "#f43f5e",
  "Internal solid infill": "#06b6d4",
  "Sparse infill": "#10b981",
  "Bridge": "#3b82f6",
  "Gap infill": "#a855f7",
  "Support": "#8b5cf6",
  "Support interface": "#c084fc",
  "Skirt": "#64748b",
  "Brim": "#64748b",
  "Travel": "rgba(148, 163, 184, 0.35)",
};

export function featureColor(name: string): string {
  if (FEATURE_COLORS[name]) return FEATURE_COLORS[name];
  if (name.toLowerCase().includes("wall")) return "#f59e0b";
  if (name.toLowerCase().includes("infill")) return "#14b8a6";
  if (name.toLowerCase().includes("support")) return "#8b5cf6";
  return "#60a5fa";
}

function shadeHex(hex: string, factor: number): string {
  const clean = hex.replace("#", "");
  if (clean.length < 6) return hex;
  const r = Math.min(255, Math.max(0, Math.round(parseInt(clean.slice(0, 2), 16) * factor)));
  const g = Math.min(255, Math.max(0, Math.round(parseInt(clean.slice(2, 4), 16) * factor)));
  const b = Math.min(255, Math.max(0, Math.round(parseInt(clean.slice(4, 6), 16) * factor)));
  return `rgb(${r},${g},${b})`;
}

export class PlateViewer3D {
  private canvas: HTMLCanvasElement;
  private ctx: CanvasRenderingContext2D;
  private yaw = -0.68;
  private pitch = 0.72;
  private zoom = 2.1;
  private target: [number, number, number] = [128, 128, 10];
  private panX = 0;
  private panY = 0;

  private meshes: MeshPart[] = [];
  private layers: GcodeLayerData[] = [];
  private viewMode: "auto" | "model" | "toolpath" | "overlay" = "auto";
  private showTravel = false;

  private dragging = false;
  private dragPan = false;
  private lastX = 0;
  private lastY = 0;
  private rafPending = false;

  constructor(canvas: HTMLCanvasElement) {
    this.canvas = canvas;
    const context = canvas.getContext("2d");
    if (!context) throw new Error("Canvas 2D context unavailable");
    this.ctx = context;
    this.bindEvents();
    this.resize();
  }

  private bindEvents(): void {
    const ro = new ResizeObserver(() => this.resize());
    if (this.canvas.parentElement) ro.observe(this.canvas.parentElement);

    this.canvas.addEventListener("contextmenu", (e) => e.preventDefault());
    this.canvas.addEventListener("mousedown", (e) => {
      this.dragging = true;
      this.dragPan = e.button === 2 || e.shiftKey;
      this.lastX = e.clientX;
      this.lastY = e.clientY;
    });
    window.addEventListener("mousemove", (e) => {
      if (!this.dragging) return;
      const dx = e.clientX - this.lastX;
      const dy = e.clientY - this.lastY;
      this.lastX = e.clientX;
      this.lastY = e.clientY;
      if (this.dragPan) {
        this.panX += dx;
        this.panY += dy;
      } else {
        this.yaw += dx * 0.008;
        this.pitch = Math.max(0.05, Math.min(Math.PI - 0.05, this.pitch - dy * 0.008));
      }
      this.scheduleRender();
    });
    window.addEventListener("mouseup", () => {
      this.dragging = false;
    });
    this.canvas.addEventListener(
      "wheel",
      (e) => {
        e.preventDefault();
        const factor = e.deltaY > 0 ? 0.9 : 1.11;
        this.zoom = Math.max(0.3, Math.min(40, this.zoom * factor));
        this.scheduleRender();
      },
      { passive: false },
    );
  }

  resize(): void {
    const rect = this.canvas.parentElement?.getBoundingClientRect();
    if (!rect || rect.width < 10 || rect.height < 10) return;
    const dpr = window.devicePixelRatio || 1;
    this.canvas.width = Math.round(rect.width * dpr);
    this.canvas.height = Math.round(rect.height * dpr);
    this.scheduleRender();
  }

  setMeshes(meshes: MeshPart[], fitCamera = true): void {
    this.meshes = meshes;
    if (fitCamera) this.fit();
    this.scheduleRender();
  }

  setLayers(layers: GcodeLayerData[]): void {
    this.layers = layers;
    this.scheduleRender();
  }

  setViewMode(mode: "auto" | "model" | "toolpath" | "overlay"): void {
    this.viewMode = mode;
    this.scheduleRender();
  }

  setShowTravel(show: boolean): void {
    this.showTravel = show;
    this.scheduleRender();
  }

  setCameraPreset(preset: "iso" | "top" | "front"): void {
    if (preset === "iso") {
      this.yaw = -0.68;
      this.pitch = 0.72;
    } else if (preset === "top") {
      this.yaw = 0;
      this.pitch = 0.05;
    } else {
      this.yaw = 0;
      this.pitch = Math.PI / 2 - 0.04;
    }
    this.fit();
    this.scheduleRender();
  }

  fit(): void {
    let xmin = 1e9, xmax = -1e9, ymin = 1e9, ymax = -1e9, zmin = 1e9, zmax = -1e9;
    for (const m of this.meshes) {
      xmin = Math.min(xmin, m.bbox_mm.x_min);
      xmax = Math.max(xmax, m.bbox_mm.x_max);
      ymin = Math.min(ymin, m.bbox_mm.y_min);
      ymax = Math.max(ymax, m.bbox_mm.y_max);
      zmin = Math.min(zmin, m.bbox_mm.z_min);
      zmax = Math.max(zmax, m.bbox_mm.z_max);
    }
    if (xmin > xmax) {
      this.target = [128, 128, 0];
      this.zoom = 1.6;
    } else {
      this.target = [(xmin + xmax) / 2, (ymin + ymax) / 2, (zmin + zmax) / 2];
      const span = Math.max(xmax - xmin, ymax - ymin, zmax - zmin, 20);
      const minDim = Math.min(this.canvas.width || 600, this.canvas.height || 400) / (window.devicePixelRatio || 1);
      this.zoom = Math.max(0.6, Math.min(18, (minDim * 0.62) / span));
    }
    this.panX = 0;
    this.panY = 0;
  }

  private scheduleRender(): void {
    if (this.rafPending) return;
    this.rafPending = true;
    requestAnimationFrame(() => {
      this.rafPending = false;
      this.render();
    });
  }

  private project(x: number, y: number, z: number, cx: number, cy: number): [number, number, number] {
    const dx = x - this.target[0];
    const dy = y - this.target[1];
    const dz = z - this.target[2];
    const cyaw = Math.cos(this.yaw);
    const syaw = Math.sin(this.yaw);
    const cp = Math.cos(this.pitch);
    const sp = Math.sin(this.pitch);

    const rx = dx * cyaw - dy * syaw;
    const ry = dx * syaw + dy * cyaw;
    const vy = ry * cp + dz * sp;
    const depth = -ry * sp + dz * cp;
    return [cx + rx * this.zoom + this.panX, cy - vy * this.zoom + this.panY, depth];
  }

  render(): void {
    const dpr = window.devicePixelRatio || 1;
    const w = this.canvas.width;
    const h = this.canvas.height;
    const ctx = this.ctx;
    ctx.setTransform(1, 0, 0, 1, 0, 0);
    ctx.clearRect(0, 0, w, h);
    if (w < 4 || h < 4) return;

    ctx.scale(dpr, dpr);
    const cw = w / dpr;
    const ch = h / dpr;
    const cx = cw / 2;
    const cy = ch / 2;

    // 1. 256x256 build plate grid at Z=0
    ctx.lineWidth = 1;
    for (let g = 0; g <= 256; g += 16) {
      const major = g % 64 === 0;
      ctx.strokeStyle = major ? "rgba(148,163,184,0.28)" : "rgba(148,163,184,0.11)";
      const [x0, y0] = this.project(g, 0, 0, cx, cy);
      const [x1, y1] = this.project(g, 256, 0, cx, cy);
      ctx.beginPath();
      ctx.moveTo(x0, y0);
      ctx.lineTo(x1, y1);
      ctx.stroke();

      const [a0, b0] = this.project(0, g, 0, cx, cy);
      const [a1, b1] = this.project(256, g, 0, cx, cy);
      ctx.beginPath();
      ctx.moveTo(a0, b0);
      ctx.lineTo(a1, b1);
      ctx.stroke();
    }

    // Origin axes (X red, Y green)
    const [ox, oy] = this.project(0, 0, 0, cx, cy);
    const [xx, xy] = this.project(36, 0, 0, cx, cy);
    const [yx, yy] = this.project(0, 36, 0, cx, cy);
    ctx.lineWidth = 2;
    ctx.strokeStyle = "#ef4444";
    ctx.beginPath();
    ctx.moveTo(ox, oy);
    ctx.lineTo(xx, xy);
    ctx.stroke();
    ctx.strokeStyle = "#22c55e";
    ctx.beginPath();
    ctx.moveTo(ox, oy);
    ctx.lineTo(yx, yy);
    ctx.stroke();

    const hasLayers = this.layers.length > 0;
    const drawModel =
      this.viewMode === "model" ||
      this.viewMode === "overlay" ||
      (this.viewMode === "auto" && !hasLayers);
    const drawLayers =
      hasLayers &&
      (this.viewMode === "toolpath" || this.viewMode === "overlay" || this.viewMode === "auto");
    const ghostModel = this.viewMode === "overlay" && hasLayers;

    // 2. Render 3D mesh triangles (painter-sorted, shaded)
    if (drawModel && this.meshes.length > 0) {
      interface TriDraw {
        depth: number;
        x0: number; y0: number; x1: number; y1: number; x2: number; y2: number;
        fill: string;
      }
      const list: TriDraw[] = [];
      for (const m of this.meshes) {
        const arr = m.tris;
        for (let i = 0; i + 8 < arr.length; i += 9) {
          const ax = arr[i], ay = arr[i + 1], az = arr[i + 2];
          const bx = arr[i + 3], by = arr[i + 4], bz = arr[i + 5];
          const cx3 = arr[i + 6], cy3 = arr[i + 7], cz3 = arr[i + 8];
          const ux = bx - ax, uy = by - ay, uz = bz - az;
          const vx = cx3 - ax, vy = cy3 - ay, vz = cz3 - az;
          const nx = uy * vz - uz * vy;
          const ny = uz * vx - ux * vz;
          const nz = ux * vy - uy * vx;
          const nlen = Math.hypot(nx, ny, nz) || 1;
          const shade = 0.52 + 0.48 * Math.max(0, (nx * 0.45 + ny * 0.3 + nz * 0.85) / nlen);

          const [px0, py0, d0] = this.project(ax, ay, az, cx, cy);
          const [px1, py1, d1] = this.project(bx, by, bz, cx, cy);
          const [px2, py2, d2] = this.project(cx3, cy3, cz3, cx, cy);
          list.push({
            depth: (d0 + d1 + d2) / 3,
            x0: px0, y0: py0, x1: px1, y1: py1, x2: px2, y2: py2,
            fill: shadeHex(m.color, shade),
          });
        }
      }
      list.sort((a, b) => a.depth - b.depth);
      ctx.save();
      ctx.globalAlpha = ghostModel ? 0.18 : 0.94;
      for (const t of list) {
        ctx.fillStyle = t.fill;
        ctx.beginPath();
        ctx.moveTo(t.x0, t.y0);
        ctx.lineTo(t.x1, t.y1);
        ctx.lineTo(t.x2, t.y2);
        ctx.closePath();
        ctx.fill();
      }
      ctx.restore();
    }

    // 3. Render G-code layer segments
    if (drawLayers) {
      const topIdx = this.layers.length - 1;
      for (let li = 0; li < this.layers.length; li++) {
        const layerObj = this.layers[li];
        const isCurrent = li === topIdx;
        ctx.save();
        ctx.globalAlpha = isCurrent ? 0.96 : 0.28 + 0.2 * (li / Math.max(1, topIdx));
        ctx.lineWidth = isCurrent ? 1.8 : 1.1;
        for (const [feat, coords] of Object.entries(layerObj.features)) {
          if (feat === "Travel" && !this.showTravel) continue;
          ctx.strokeStyle = featureColor(feat);
          ctx.beginPath();
          for (let i = 0; i + 5 < coords.length; i += 6) {
            const [sx0, sy0] = this.project(coords[i], coords[i + 1], coords[i + 2], cx, cy);
            const [sx1, sy1] = this.project(coords[i + 3], coords[i + 4], coords[i + 5], cx, cy);
            ctx.moveTo(sx0, sy0);
            ctx.lineTo(sx1, sy1);
          }
          ctx.stroke();
        }
        ctx.restore();
      }
    }
  }
}
