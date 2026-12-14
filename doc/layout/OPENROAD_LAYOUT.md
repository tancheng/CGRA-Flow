# OpenROAD Headless RTL-to-GDSII Layout Guide

This guide walks through generating a single-CGRA SystemVerilog design with VectorCGRA and running the full OpenROAD-flow-scripts (ORFS) RTL-to-GDSII flow headlessly inside Docker — including automatic offscreen layout image rendering (`final_all.webp`, `final_routing.webp`, `final_placement.webp`, `final_clocks.webp`, `final_congestion.webp`).

---

## 1. Key Tips Before Running

1. **Use Yosys `slang` directly (skip `sv2v`)**:
   - Converting PyMTL3 SystemVerilog through `sv2v` lowers array-indexed muxes into dynamic multiplier part-selects (`in_[(N - sel) * W +: W]`), which Yosys maps to large barrel shifters (~4× instance/area bloat).
   - `docker/config.mk` and `tools/rtl2layout.sh` now enable `SYNTH_HDL_FRONTEND = slang` and `SYNTH_HIERARCHICAL = 0` by default, reducing a full-featured 2×2 single CGRA from **1.49M** to **0.38M** instances.
2. **Choose the PDK based on available RAM**:
   - **`nangate45`** (default in the Local Web UI): low routing-grid memory; a slim 2×2 CGRA (`add + mem`, 16-bit, ~128k instances) finishes end-to-end GDSII in **~5.6 GB peak RAM** — safe on a 16–32 GB laptop/workstation.
   - **`asap7`**: 7nm sub-litho track pitch + 21 layers creates ~14M M1/V1 obstacle shapes even on ~230k instances; detailed routing typically requires **32–64+ GB RAM** (recommended on a server).
3. **Always cap Docker container memory** (`--memory=... --memory-swap=...`) on laptops so an OOM kills only the container instead of freezing the host.

---

## 2. Option A: Local Offline Web UI (Browser, Recommended)

The browser-based Local Web UI runs inside the same `ghcr.io/tancheng/cgra-flow:local-web-ui` Docker container (no X11/XQuartz required):

```bash
docker pull --platform linux/amd64 ghcr.io/tancheng/cgra-flow:local-web-ui

docker run --rm --platform linux/amd64 \
  --memory=16g --memory-swap=16g --cpus=6 \
  -p 127.0.0.1:8080:8080 \
  ghcr.io/tancheng/cgra-flow:local-web-ui
```

1. Open **http://localhost:8080** in your browser.
2. In **Design**, configure a single CGRA (e.g., 2×2 tiles; for a 16 GB laptop, keep FU types slim such as `add` + `mem`) and click **Generate SVerilog**.
3. Open the **Layout** tab:
   - **Report Area/Power** (left): runs **CACTI** (SPM area/power), **ORFS `make synth` / Yosys (`slang`)** (tile area), and **OpenSTA** (tile logic power).
   - **Place and Route** (right): choose **`nangate45`** (or `asap7` on a ≥64 GB server) and click **RTL → Layout**.
4. Once finished, switch between the rendered layout tabs directly in the browser (**Full Layout**, **Routing**, **Congestion**, **Clock Tree**, **Placement**, **IR Drop**).

### Verified Platform & Step-by-Step Timings (Local Web UI)

The end-to-end Local Web UI flow was verified on the following laptop environment:

| Parameter | Value |
|---|---|
| Host Machine | MacBook Air, Apple M4 (10-core CPU), 32 GB Unified Memory |
| Host OS | macOS 26.6.2 (Docker Desktop `linux/amd64` via Rosetta emulation) |
| Docker Limits | `--memory=16g --memory-swap=16g --cpus=6` |
| Design | 1×1 CGRA, 2×2 tiles, 32-bit datapath, slim FUs (`add` + `mem`), `nangate45` |

> **Tip:** Running `linux/amd64` containers on Apple Silicon uses Rosetta binary translation. On a native x86_64 Linux workstation/server, synthesis and P&R are typically **2–3× faster**.

#### High-Level UI Steps

| Step | UI Action | Observed Time | Peak RAM | Verified Output |
|---|---|---|---|---|
| 1 | `docker pull` + container boot | ~1–3 min (pull) / <5 s (boot) | ~0.2 GB | Local UI live at `http://localhost:8080` |
| 2 | **3. Verification → Generate SVerilog** | **~8 s** (`7.9 s`) | ~0.5 GB | `CgraTemplateRTL__provided__pickled.v` |
| 3 | **4. Layout → Report Area/Power** (`CACTI` + `ORFS make synth`/`slang` + `OpenSTA`) | **~22.5 min** (`1349 s`)* | ~1.2 GB | Tiles: `1.3173 mm²` / `634 mW`; SPM: `0.2743 mm²` / `23.0 mW` |
| 4 | **4. Layout → RTL → Layout** (`nangate45`, full ORFS + 6-view render) | **~198 min** (`3h 18m`) | **11.47 GB** | **0 DRC, 0 antenna, WNS/TNS = 0.00**, all 6 views rendered |

*\*Step 3 overlapped with Step 4 synthesis for ~16 min in our test; standalone runtime is ~12–15 min.*

#### OpenROAD Stage Breakdown (Step 4, 32-bit 2×2 Slim CGRA on `nangate45`)

| ORFS Stage | Elapsed Time | Peak Memory |
|---|---|---|
| `1_1_yosys_canonicalize` + `1_2_yosys` + `1_synth` | `25m 30s` | `1.64 GB` |
| `2_1_floorplan` – `2_4_floorplan_pdn` | `3m 19s` | `1.07 GB` |
| `3_1_place_gp_skip_io` – `3_5_place_dp` | `23m 00s` | `2.11 GB` |
| `4_1_cts` (Clock Tree Synthesis) | `10m 38s` | `2.00 GB` |
| `5_1_grt` (Global Route) | `39m 04s` | `5.09 GB` |
| `5_2_route` (Detailed Route) | `75m 44s` | **`11.47 GB`** |
| `5_3_fillcell` + `6_1_fill` + `6_1_merge` + `6_report` (GDSII + 6 `.webp` views) | `18m 11s` | `5.81 GB` |
| **Total (`RTL → Layout`)** | **`197m 39s`** | **`11.47 GB`** |

> **16-bit vs 32-bit note:** The Local Web UI generates 32-bit `CgraTemplateRTL` (~270k active instances, `11.47 GB` peak RAM, `~3h 18m`). For faster experiments via CLI (Option B below), a 16-bit slim 2×2 CGRA (~128k instances) completes in **`~67 min`** with **`5.64 GB`** peak RAM on the same MacBook Air.

---

## 3. Option B: Headless CLI Reproduction (Docker Shell)

### Step 1: Launch the CGRA-Flow Docker container (memory-capped)

```bash
docker pull --platform linux/amd64 ghcr.io/tancheng/cgra-flow:local-web-ui

docker run -it --rm --platform linux/amd64 \
  --memory=16g --memory-swap=16g --cpus=6 \
  -v "$(pwd)/layout_out:/work_out" \
  --entrypoint bash \
  ghcr.io/tancheng/cgra-flow:local-web-ui
```

### Step 2: Generate a single-CGRA SystemVerilog file

Inside the container, create a slim 2×2 architecture YAML (or edit `VectorCGRA/cgra/test/arch.yaml`) and translate `CgraTemplateRTL` without running full simulation:

```bash
source /WORK_REPO/venv/bin/activate
mkdir -p /WORK_REPO/CGRA-Flow/VectorCGRA/build
cd /WORK_REPO/CGRA-Flow/VectorCGRA/build

cat <<'EOF' > arch_slim.yaml
multi_cgra_defaults:
  rows: 1
  columns: 1
cgra_defaults:
  rows: 2
  columns: 2
  configMemSize: 4
tile_defaults:
  num_registers: 4
  fu_types: ["add", "mem"]
EOF

python3 - <<'PY'
import sys
sys.path.insert(0, "/WORK_REPO/CGRA-Flow")
from pymtl3.passes.backends.verilog import VerilogPlaceholderPass, VerilogTranslationPass
from VectorCGRA.cgra.test import CgraTemplateRTL_test as T

def _translate_only(model, cmdline_opts, duts=None):
    for name in (duts or ["dut"]):
        getattr(model, name).set_metadata(VerilogTranslationPass.enable, True)
    model.apply(VerilogPlaceholderPass())
    model.apply(VerilogTranslationPass())
    return model

T.config_model_with_cmdline_opts = _translate_only
T.run_sim = lambda *a, **k: print("SVerilog translation done.")
opts = dict(test_verilog="", test_yosys_verilog="", dump_textwave=False,
            dump_vcd=False, dump_vtb=False, max_cycles=None)
T.test_cgra_universal(opts, arch_yaml_path="/WORK_REPO/CGRA-Flow/VectorCGRA/build/arch_slim.yaml")
PY

cp CgraTemplateRTL__pickled.v CgraTemplateRTL__provided__pickled.v
```

### Step 3: Run headless OpenROAD RTL-to-GDSII + offscreen image export

`tools/rtl2layout.sh` sets `QT_QPA_PLATFORM=offscreen` automatically so OpenROAD renders all layout images during stage `6_report` without X11 or GUI:

```bash
PLATFORM=nangate45 NUM_CORES=4 /WORK_REPO/CGRA-Flow/tools/rtl2layout.sh
```

> To run on ASAP7 on a large-memory server (≥64 GB RAM), set `PLATFORM=asap7`.

### Step 4: Collect GDSII and layout images

Outputs are written under `/OpenROAD-flow-scripts/flow/`:

```bash
cp /OpenROAD-flow-scripts/flow/results/nangate45/CgraTemplateRTL/base/6_final.gds /work_out/
cp /OpenROAD-flow-scripts/flow/reports/nangate45/CgraTemplateRTL/base/final_*.webp /work_out/
```

To convert `.webp` to `.png` on macOS (or with ImageMagick/Pillow on Linux):

```bash
# macOS
for f in layout_out/final_*.webp; do sips -s format png "$f" --out "${f%.webp}.png"; done
```

---

## 4. Sample Reference Run (`nangate45`, 2×2 Single CGRA, 16-bit, `add + mem`)

| Metric | Result |
|---|---|
| Platform | `nangate45` |
| Synthesized Instances | 127,634 (24,018 sequential cells) |
| Core Area / Utilization | 258,321 µm² (42% utilization) |
| Total Wirelength / Vias | 2,910,875 µm / 1,004,538 vias |
| Timing Signoff | WNS = 0.00, TNS = 0.00 |
| Physical Signoff | **0 DRC violations, 0 antenna violations** |
| Peak Memory (entire flow) | **5.64 GB** (Detailed Route peak; Synth 1.06 GB, Place 1.12 GB, CTS 1.00 GB, GRT 2.52 GB) |

### Rendered Layouts

| Full Layout (`final_all.png`) | Detailed Routing (`final_routing.png`) |
|---|---|
| ![Full Layout](final_all.png) | ![Detailed Routing](final_routing.png) |

| Standard-Cell Placement (`final_placement.png`) | Clock Tree (`final_clocks.png`) |
|---|---|
| ![Placement](final_placement.png) | ![Clock Tree](final_clocks.png) |

### Routing Congestion Heatmap (`final_congestion.png`)

Local orange clusters correspond to tile crossbars and ring routers; global routing converged with **0 overflow** and detailed routing finished with **0 DRC violations**:

![Congestion Heatmap](final_congestion.png)
