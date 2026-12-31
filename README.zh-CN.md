# vibe-printing

[English](README.md) | **简体中文**

**开源、以智能体为先（agent-first）的 3D 打印平台：** 涵盖耗材配置与耗材卷管理、带切片前几何分析的无头（headless）OrcaSlicer 切片、自适应摄像头打印监控，以及可扩展传感器的自动校准——以拓竹 Bambu Lab（P1S / X1 / A1）作为主要参考打印机，并面向其他品牌打印机与 DIY 传感器进行可扩展设计。

完整系统架构、可插拔的 **打印机驱动 / 传感器硬件抽象层（Sensor HAL）** 设计（从纯摄像头的视觉自动流量 Auto-Flow 与压力提前 Pressure Advance 校准起步）以及分阶段路线图，请参阅 [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md)。

## 为什么选择 vibe-printing

* **对智能体友好、可移植的预设管理：** 以整洁的 JSON 文件（位于 `presets/` 或 `profiles/`）管理 `machine`、`process` 和 `filament` 预设，支持继承链检查、差异对比（diff）、在 722 个 OrcaSlicer 参数键中检索，以及完整的创建/更新/克隆 CRUD 操作。不会因云同步丢失预设，不会分散在 AppData 中，也无需重启 GUI。
* **耗材卷库存与吸湿健康管理（`inventory/spools.json` + 可选 Spoolman）：** 通过带跨进程文件锁的原子写入 JSON 追踪耗材卷，支持电子秤称重录入、两阶段 Bambu AMS RFID/槽位核对与湿度记录、在 `analyze_model` 与 `slice_model` 中内置基于暴露累积模型的吸湿烘干建议、打印前耗材余量检查（`start_print` 与 `send_to_bambu_connect`）、幂等的监控自动扣减，以及可选的零额外依赖 Spoolman 拉取/推送同步。详见 [`docs/PHASE1_FILAMENT_INVENTORY.md`](docs/PHASE1_FILAMENT_INVENTORY.md)。
* **无头 OrcaSlicer CLI（支持 Bambu Studio 回退）：** 在隔离的 `--datadir` 下以无头模式运行 `orca-slicer`，自动解析继承链、修补 `different_settings_to_system`、将单耗材 3MF 重映射至槽位 1，并逐项校验所请求的覆写参数是否已生效于生成的 G-code。
* **切片前几何与材料检查（`analyze_model` 与 `geometry_auto`）：** 纯 Python STL/3MF 几何传感器可在 200 ms 内检测底部/顶部接触面积、悬垂、凸包圆度、槽口/孔环复杂度、热床/禁打区边距以及多实体重叠。默认（`advisory_mode="suggest"`）输出结合预设差异的结构化建议（以及切片后的首层短行程 G-code 诊断），并可通过 `algorithms=["geometry_auto"]` 或 `advisory_mode="auto"` 可选地自动应用安全的参数调优（绝不会静默修改倒置/多实体几何，也不会覆盖 `ManufacturingIntent` 或显式参数覆写）。
* **开箱即用的进阶切片算法：**
  * **自适应几何感知：** `geometry_auto`（针对圆形底座、大面积平整 PETG 首层、贴近热床的 `no_brim`、槽口流量补偿以及高瘦件稳定性的上下文感知预检覆写）。
  * **原生 OrcaSlicer 参数组合：** `scarf_seam`、`scarf_seam_all`、`z_anti_aliasing`、`small_area_flow_comp`、`overhang_printable`、`adaptive_gyroid`、`arachne_structural`、`high_impact`、`lightweight_lightning`、`fuzzy_skin`、`fuzzy_skin_grip`、`spiral_vase`、`top_ironing`。
  * **G-code 后处理器（直接作用于 `.gcode.3mf` 内部并更新 MD5）：** `bricklayers`（交错互锁壁面）、`nonplanar_infill`（有界正弦 Z 轴波浪填充）以及 `external_script` 外部脚本钩子。
  * **编程式 G-code 打包：** 通过 `package_gcode` 将原始 G-code 或 FullControl G-code 打包为可直接交由拓竹打印机使用的 `.gcode.3mf`。
* **自适应打印监控：** 分层 MQTT 遥测 + 局域网摄像头 + 本地 CV 预筛选 + 按需视觉巡检，并配备安全的自动暂停保护机制。
* **视觉自动流量与压力提前校准（P1S / X1 / A1）：** 自动生成紧凑的刚性装配 `.gcode.3mf` 校准测试盘（含 4 个角部 L 型定位基准、YOLO/Fine 流量比测试块精准逐块相对挤出缩放、以及 90° 压力提前 V 形测试条逐条注入拓竹 `M900 K... L1000 M10`），通过 P1S 局域网 6000 端口摄像头、手机照片、HTTP/MJPEG 快照或 USB 微距摄像头采集图像（`camera.py`），执行透视矫正与本地 CV 评分并输出诊断拼图（`analyze_calibration_capture`），经确认后安全写回耗材预设、按喷嘴合并耗材卷校准溯源并记录至 `ledger/calibrations.jsonl`（`apply_calibration_result`）。详见 [`docs/PHASE2_AUTO_CALIBRATION.md`](docs/PHASE2_AUTO_CALIBRATION.md)。
* **`vibe-cading` 与 `vibe-cading-platform` 契约（`*.print.json` 与 `ManufacturingIntent` v1.0）：** 模型携带制造意图及 CAD 侧已应用的公差元数据（`schemas/print_intent.schema.json`），使切片器自动避免重复施加 XY 间隙与已建模的象脚补偿（并在 `elephant_foot_relief_modeled: false` 时输出结构化的 `elefant_foot_compensation` 建议）、通过临时 `Metadata/model_settings.config` 为多实体 `.3mf`（含 `<components>` 装配体）逐体应用 `structural.reinforced_regions` 局部强化参数、将区域级 `features[*].constraints`（例如 `fine_layers` 偏好/禁止 Z 区间）转换为 `Metadata/layer_config_ranges.xml` 高度区间修改器（对无法自动应用的约束显式发出告警，绝不静默丢弃），并支持 `include_bodies` / `exclude_bodies` 实体筛选以及面向 `.3mf`/`.stl` 的原生 `copies` 多份排盘复制。
* **内置切片 UI 与桌面切片软件交接：** 在 Antigravity 中打开交互式 MCP 应用（`open_slicer_ui`），提供 3D 打印盘与 G-code 分层预览器（支持显示 Bricklayers 交错壁面与非平面 Z 轴刀路）以及预设/算法控制；支持通过 `open_in_slicer` 交接至 **OrcaSlicer GUI**（用于接缝/支撑绘制）或 **Bambu Studio**，以及通过 **Bambu Connect** / **局域网（LAN）** 下发打印（`start_print` 必须传入 `user_confirmed=True`，并在 FTPS 上传期间及下发 MQTT 启动指令前持续检查 MCP 取消信号）。

## 个人数据分离与可选的 GitHub Gist 同步

请勿在本仓库中提交个人打印机配置、调优后的耗材预设、耗材卷库存及打印笔记。可将 `VIBE_PRINTING_DATA_DIR`（或 `VIBE_PRINTING_PRESETS_DIR` / `VIBE_PRINTING_WORKSPACE`）指向你自己的个人数据目录；如果希望在多台设备间进行便携的版本化备份，可以**按需启用私有 GitHub Gist 同步个人配置、耗材卷库存与笔记**（绝不同步 `.env`、打印机序列号/访问码或 `.runtime/` 二进制产物）。计划中的 Gist 同步工作流与扁平文件清单（manifest）布局详见 [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md#1-personal-data-decoupling--opt-in-github-gist-sync)。

## 快速开始

```bash
python -m venv .venv
.venv/Scripts/python -m pip install -e ".[dev]"
```

运行测试：

```bash
pytest
```

使用 CLI：

```bash
# 搜索 OrcaSlicer 参数键
vibe-printing search-settings scarf

# 创建由仓库管理的耗材预设
vibe-printing create-preset filament "My PETG - Tuned" --inherits "PolyLite PETG @BBL X1C" --set nozzle_temperature=245

# 切片前检查几何与材料建议（<200ms）
vibe-printing analyze model.stl --filament "My PETG - Tuned" --process "0.20mm Standard @BBL X1C"

# 使用 geometry_auto + Scarf Seam + Z Anti-Aliasing + Bricklayers 进行无头切片
vibe-printing slice model.stl --filament "My PETG - Tuned" --algo geometry_auto --algo scarf_seam --algo z_anti_aliasing --algo bricklayers --bambu-connect

# 一次排盘切片 2 份副本（自动保留内嵌 ManufacturingIntent、局部强化与高度区间修改器）
vibe-printing slice part.3mf --filament "My PETG - Tuned" --copies 2

# 切片多实体 .3mf 套件并跳过指定实体（按实体的 reinforced_regions 强化参数会自动生效）
vibe-printing slice kit.3mf --filament "My PETG - Tuned" --exclude-body shaft_coupler_d3175

# 追踪耗材卷、同步 AMS，并检查打印前余量是否充足
vibe-printing spools add --name "PolyLite PETG - Blue #1" --brand Polymaker --material PETG --color Blue --preset "My PETG - Tuned" --initial-weight 1000 --empty-weight 140 --ams-slot 1
vibe-printing spools sync-ams
vibe-printing spools dry polymaker-petg-blue-01 --temp 65 --hours 6
vibe-printing spools check .runtime/out/<job>/model.gcode.3mf --ams-slot 1

# 在 OrcaSlicer GUI 中打开已切片的 .gcode.3mf（或模型与预设）以绘制接缝/支撑
vibe-printing open model.3mf --filament "My PETG - Tuned" --algo scarf_seam

# P1S 视觉自动流量与压力提前校准（生成 -> 打印 -> 分析 -> 预览/应用）
vibe-printing calibrate generate --filament "My PETG - Tuned" --mode both --bambu-connect
vibe-printing calibrate analyze .runtime/out/<job>/<cal>.gcode.3mf --image plate_photo.jpg
vibe-printing calibrate apply --preset "My PETG - Tuned" --flow-ratio 0.96 --pa 0.032 --dry-run
vibe-printing calibrate apply --preset "My PETG - Tuned" --flow-ratio 0.96 --pa 0.032 --spool-id polymaker-petg-blue-01 --yes
```

## 切片 UI 开发

Antigravity MCP 应用前端源码位于 `ui/`，通过 `npm --prefix ui run build` 编译生成 `src/vibe_printing/ui/app.html`。调试 UI HTML 时可设置 `VIBE_PRINTING_APP_HTML`，无需重新安装包。

## 环境变量

* `ORCA_SLICER_EXE` — `orca-slicer` 可执行文件路径（会自动从 `.runtime/orcaslicer/`、常见系统安装路径或 `PATH` 中查找）
* `ORCA_PROFILES_DIR` — OrcaSlicer 的 `resources/profiles` 目录路径
* `BAMBU_STUDIO_EXE` — 可选的回退切片器（Bambu Studio）可执行文件路径
* `VIBE_PRINTING_WORKSPACE` — 包含 `presets/` 或 `profiles/` 的工作区根目录
* `VIBE_PRINTING_DATA_DIR` — 可选的独立个人数据目录，用于存放 `profiles/` 和 `inventory/spools.json`
* `VIBE_PRINTING_PRESETS_DIR` — 覆盖预设目录路径
* `VIBE_PRINTING_INVENTORY_PATH` — 覆盖 `inventory/spools.json` 文件路径
* `SPOOLMAN_URL` — 可选的 Spoolman 服务基础 URL（例如 `http://localhost:7912`），用于按需执行拉取/推送同步
* `VIBE_PRINTING_CAMERA_URL` — 可选的 HTTP(S) 静态快照或 MJPEG 摄像头流 URL，用于视觉自动校准
* `VIBE_PRINTING_DATADIR` — 传递给 OrcaSlicer 的隔离 `--datadir` 目录路径
* `BAMBU_PRINTER_IP`、`BAMBU_PRINTER_SERIAL`、`BAMBU_ACCESS_CODE` — 可选的局域网状态查询、AMS 读取与直连打印凭证
