<pre>
========================================================

   ________________  ___         ________
  / ____/ ____/ __ \/   |       / ____/ /___ _      __
 / /   / / __/ /_/ / /| |______/ /_  / / __ \ | /| / /
/ /___/ /_/ / _, _/ ___ /_____/ __/ / / /_/ / |/ |/ /
\____/\____/_/ |_/_/  |_|    /_/   /_/\____/|__/|__/


========================================================
</pre>
[![Github Action](https://github.com/tancheng/CGRA-Flow/actions/workflows/main.yml/badge.svg)](https://github.com/tancheng/CGRA-Flow/actions/workflows/main.yml)
[![License](https://img.shields.io/badge/License-BSD_3--Clause-blue.svg)](https://opensource.org/licenses/BSD-3-Clause)

CGRA-Flow is an integrated framework for CGRA compilation, exploration, synthesis, and development.

User Interface Snapshot/Demo
--------------------------------------------------------------------------

https://github.com/user-attachments/assets/2fd19cbf-a820-42cf-97e7-f1f2f20e5b26

An online demo of the web UI is available at https://cgra-flow.vercel.app (click "Try as Guest", no sign-up needed). It supports visual architecture design, built-in and custom C/C++/MLIR kernel compilation & mapping, DFG/instruction visualization, **Zeonica cycle-accurate dataflow simulation with a per-cycle trace viewer**, PyMTL3 RTL component tests, SystemVerilog generation, and **Bring-Your-Own GitHub Actions** synthesis/layout dispatch ([setup template](templates/github-actions-runner/README.md)). The web UI source is at [tancheng/cgra-flow-ui](https://github.com/tancheng/cgra-flow-ui). To run the full offline RTL-to-GDSII flow locally, use the Docker image below.

### Web UI Workflow
| Tab | What you can do |
|---|---|
| **1. Design** | Edit single or heterogeneous multi-CGRA arrays (per-CGRA size, per-tile FUs, links, 8/16/32-bit), or ask the **AI Assistant**. With **Agent Loop** on, the assistant can apply an architecture, write a C/C++ kernel, map it, and simulate it on its own. |
| **2. Mapping** | Compile built-in benchmarks or an uploaded `.c`/`.cpp`/`.mlir` kernel with Neura; inspect the DFG and animate the modulo schedule. |
| **3. Simulation & Verification** | Run the mapped kernel on [Zeonica](https://github.com/sarchlab/zeonica) and compare it with a native C/C++ Golden; replay the cycle-by-cycle trace. **Run Tests** checks every mapped kernel on VectorCGRA RTL (Verilator, with PyMTL3 fallback) and runs the pytest suite. Generate SystemVerilog. |
| **4. Layout** | Area/power (CACTI + Yosys `slang` + OpenSTA) and OpenROAD place & route with six layout views. |
| **5. Stats** | Usage statistics. |

See [doc/simulation/SIMULATION_AND_VERIFICATION.md](doc/simulation/SIMULATION_AND_VERIFICATION.md) for how simulation and verification work, custom inputs, the job API, and measured runs.

### AI Agent / MCP Server Integration
CGRA-Flow includes a zero-dependency **MCP server** (`web_ui/mcp_server.py`) and an agent co-design skill ([`skills/cgra-codesign/SKILL.md`](skills/cgra-codesign/SKILL.md)) so AI coding agents can drive CGRA architecture exploration, mapping, verification, and synthesis programmatically.


Docker
--------------------------------------------------------
| Image | Purpose |
|---|---|
| `ghcr.io/tancheng/cgra-flow:local-web-ui` | **Recommended**: Full offline Web UI + Neura + Zeonica + VectorCGRA + Verilator + CACTI + Yosys (`slang`) + OpenSTA + OpenROAD |
| `cgra/neura-flow:latest` | Headless CLI development container (also see [Docker Hub tags](https://hub.docker.com/r/cgra/cgra-flow/tags)) |

The Neura ASPLOS artifact is available on the [neura-asplos-ae](https://github.com/tancheng/CGRA-Flow/tree/neura-asplos-ae) branch.

> [!TIP]
> **Physical Layout (OpenROAD) Memory & Runtime**: With Yosys's native `slang` frontend and `nangate45`, a compact 16-bit 2×2 CGRA completes full RTL-to-GDSII P&R in **~5.6 GB peak RAM** (and a 32-bit slim 2×2 CGRA in **~11.5 GB peak RAM**), easily fitting on a 16–32 GB laptop. Larger full-FU arrays or `asap7` (7 nm) require ≥64 GB RAM. See [doc/layout/OPENROAD_LAYOUT.md](doc/layout/OPENROAD_LAYOUT.md) for verified timings, multi-view layout outputs, and headless `tools/rtl2layout.sh` usage.

### Local Web UI (Recommended — Mac / Linux / Windows, no X11 needed)
Run the full-toolchain offline Web UI (Design, Neura Mapping, Zeonica Simulation, VectorCGRA RTL Verification & SVerilog, CACTI/Yosys Synthesis, and OpenROAD Layout) in one command:
```sh
docker pull --platform linux/amd64 ghcr.io/tancheng/cgra-flow:local-web-ui
docker run --rm --platform linux/amd64 -p 127.0.0.1:8080:8080 ghcr.io/tancheng/cgra-flow:local-web-ui
```
Then open **http://localhost:8080** in your browser (no login or cloud account required).

### AI Agent / MCP Integration (External Models & Coding Agents)
The local Web UI server also exposes a zero-dependency **Model Context Protocol (MCP)** endpoint at **`http://127.0.0.1:8080/mcp`**, sharing the same live backend state as the Web UI (changes made by an external agent appear immediately in the browser).

Connect any MCP-capable client (e.g., Antigravity, Claude Code, Codex, Cursor) with:
```json
{
  "mcpServers": {
    "cgra-flow": {
      "url": "http://127.0.0.1:8080/mcp"
    }
  }
}
```
For headless or stdio-only clients:
```sh
# Direct headless stdio mode (inside the container or local venv)
python -m web_ui.mcp_server --stdio

# Or bridge stdio to a running Docker/local Web UI server
python -m web_ui.mcp_server --url http://127.0.0.1:8080/mcp
```
Pair the MCP server with the domain co-design playbook at [skills/cgra-codesign/SKILL.md](skills/cgra-codesign/SKILL.md).

### Headless Development Container
If you don't need the Web UI and want an interactive shell with the toolchain pre-installed:
```sh
docker pull cgra/neura-flow:latest
docker run -it cgra/neura-flow:latest bash
source /WORK_REPO/venv/bin/activate
```

Building Docker Image from Dockerfile
--------------------------------------------------------
If you prefer to build the base toolchain image or the Local Web UI image locally:

```sh
# Build the base toolchain image
docker build --platform linux/amd64 -f docker/Dockerfile -t cgra-flow:base .

# Build and run the Local Web UI image (Intel/AMD x86_64 or Apple Silicon via --platform linux/amd64)
docker build --platform linux/amd64 --build-arg VECTORCGRA_REF="$(git rev-parse HEAD:VectorCGRA)" --build-arg DATAFLOW_REF="$(git rev-parse HEAD:dataflow)" -f docker/Dockerfile.local-web-ui -t cgra-flow:local-web-ui .
docker run --rm --platform linux/amd64 -p 127.0.0.1:8080:8080 cgra-flow:local-web-ui
```

Execution (Manual / Local Workstation)
--------------------------------------------------------
Building the frontend bundle requires Node.js 22 (with npm), in addition to the toolchain from [Installation](#installation).
```sh
# 1. Build the Web UI frontend bundle in local offline mode (once); the old bundle is replaced only after a successful build
git clone --depth 1 https://github.com/tancheng/cgra-flow-ui.git /tmp/cgra-flow-ui
(cd /tmp/cgra-flow-ui && npm ci && VITE_LOCAL_MODE=true npm run build) && rm -rf web_ui/static && mkdir -p web_ui/static && cp -r /tmp/cgra-flow-ui/dist/. web_ui/static/

# 2. Start the local offline Web UI server on http://127.0.0.1:8080
python -m web_ui.server --host 127.0.0.1 --port 8080
```

Installation
--------------------------------------------------------

CGRA-Flow requires Python 3.11+.

Refer to the build [scripts](https://github.com/tancheng/CGRA-Flow/blob/master/.github/workflows/main.yml) or look into specific submodules for manual installation if you prefer not to use Docker.

Contribution Guide
--------------------------------------------------------
👋 Welcome Contributors!

To contribute to this project, you can clone the GitHub repository and mount your edited Python backend files into the Docker container (while keeping the prebuilt `web_ui/static` frontend bundle packaged in the image):
```shell
docker run --rm -it \
    --platform linux/amd64 \
    -p 127.0.0.1:8080:8080 \
    -v /path/to/your/cloned/CGRA-Flow/common:/WORK_REPO/CGRA-Flow/common \
    -v /path/to/your/cloned/CGRA-Flow/web_ui/__init__.py:/WORK_REPO/CGRA-Flow/web_ui/__init__.py \
    -v /path/to/your/cloned/CGRA-Flow/web_ui/portal_backend.py:/WORK_REPO/CGRA-Flow/web_ui/portal_backend.py \
    -v /path/to/your/cloned/CGRA-Flow/web_ui/server.py:/WORK_REPO/CGRA-Flow/web_ui/server.py \
    -v /path/to/your/cloned/CGRA-Flow/build/web_ui:/WORK_REPO/CGRA-Flow/build/web_ui \
    ghcr.io/tancheng/cgra-flow:local-web-ui
```

Citation
--------------------------------------------------------------------------
```
@inproceedings{tan2026neura,
  title={Neura: A Unified Framework for Hierarchical and Adaptive CGRAs},
  author={Tan, Cheng and Jiang, Miaomiao and Sun, Yuqi and Yin, Ruihong and Ou, Yanghui and Zhong, Qing and Ju, Lei and Zhang, Jeff},
  booktitle={Proceedings of the 31st ACM International Conference on Architectural Support for Programming Languages and Operating Systems, Volume 2},
  pages={1285--1300},
  year={2026}
}
```


License
--------------------------------------------------------------------------

CGRA-Flow is offered under the terms of the Open Source Initiative BSD 3-Clause License. More information about this license can be found here:

  - http://choosealicense.com/licenses/bsd-3-clause
  - http://opensource.org/licenses/BSD-3-Clause

