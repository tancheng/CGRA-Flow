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
   - **Report Area/Power** (left): runs **CACTI** (SPM area/power), **mflowgen + Yosys (`slang`)** (tile area), and **OpenSTA** (tile logic power).
   - **Place and Route** (right): choose **`nangate45`** (or `asap7` on a ≥64 GB server) and click **RTL → Layout**.
4. Once finished, switch between the rendered layout tabs directly in the browser (**Full Layout**, **Routing**, **Congestion**, **Clock Tree**, **Placement**, **IR Drop**).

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
