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
![20241028](https://github.com/tancheng/CGRA-Flow/blob/master/doc/neura-flow.gif)

An online demo of the web UI is available at https://cgra-flow.vercel.app (click "Try as Guest", no sign-up needed). It supports visual architecture design, built-in and custom C/C++/MLIR kernel compilation & mapping, DFG/instruction visualization, PyMTL3 RTL component tests, and SystemVerilog generation; logic synthesis and physical layout require a local Docker runner. The web UI source is at [tancheng/cgra-flow-ui](https://github.com/tancheng/cgra-flow-ui). To explore the full RTL-to-layout flow, please set up CGRA-Flow locally or leverage the Docker image.


Docker
--------------------------------------------------------
The docker image is available
[here](https://hub.docker.com/r/cgra/cgra-flow/tags).
The Neura artifact is available on the [neura-asplos-ae](https://github.com/tancheng/CGRA-Flow/tree/neura-asplos-ae) branch.

> **Recommended machine configuration**
> * CPU: >= 6 cores
> * Memory: 25~30G
>
> **2x2 tiles run time**:
> | clk_period (ps) | frequency (Hz) | time (hour) |
> |-------|-------|-------|
> | 1000            | 1G             | ~40         |
> | 10,000          | 100M           | ~7          |
> | 100,000         | 10M            | ~7          |

> [!TIP]
> If you encounter an OOM (out of memory) error during the RTL2Layout stage, this indicates insufficient memory on your machine.
> Based on our experience, routing for a single CGRA with 2×2 tiles requires approximately 100 GB of memory.
> You can switch to a machine with larger memory capacity to proceed with RTL2Layout.
> We provided a RTL2Layout [script](https://github.com/tancheng/CGRA-Flow/blob/master/Rtl2Layout.sh) without invoking the GUI. Please ensure to modify any custom parameters accordingly.

### Local Web UI (Recommended — Mac / Linux / Windows, no X11 needed)
Run the full-toolchain offline Web UI (Design, Neura Mapping, VectorCGRA RTL Tests & SVerilog, CACTI/Yosys Synthesis, and OpenROAD Layout) in one command:
```sh
docker pull --platform linux/amd64 ghcr.io/tancheng/cgra-flow:local-web-ui
docker run --rm --platform linux/amd64 -p 127.0.0.1:8080:8080 ghcr.io/tancheng/cgra-flow:local-web-ui
```
Then open **http://localhost:8080** in your browser (no login or cloud account required).

### Headless Development Container
If you don't need the Web UI and want an interactive shell with the toolchain pre-installed:
```sh
docker pull cgra/neura-flow:latest
docker run -it cgra/neura-flow:latest
source /WORK_REPO/venv/bin/activate
```

Building Docker Image from Dockerfile
--------------------------------------------------------
If you prefer to build the base toolchain image or the Local Web UI image locally:

```sh
# Build the Local Web UI image (Intel/AMD x86_64 or Apple Silicon via --platform linux/amd64)
docker build --platform linux/amd64 -f docker/Dockerfile.local-web-ui -t cgra-flow:local-web-ui .
```

Execution (Manual / Local Workstation)
--------------------------------------------------------
```sh
# Start the local offline Web UI server on http://127.0.0.1:8080
python -m web_ui.server --host 127.0.0.1 --port 8080
```

Installation
--------------------------------------------------------

CGRA-Flow requires Python 3.11+.

Refer to the build [scripts](https://github.com/tancheng/CGRA-Flow/blob/master/.github/workflows/main.yml) or look into specific submodules for manual installation if you prefer not to use Docker.

Contribution Guide
--------------------------------------------------------
👋 Welcome Contributors!

To contribute to this project, you can clone the GitHub repository and mount it into the Docker container so you can edit code on your host machine while testing inside the container environment:
```shell
docker run --rm -it \
    --platform linux/amd64 \
    -p 127.0.0.1:8080:8080 \
    -v /path/to/your/cloned/CGRA-Flow/common:/WORK_REPO/CGRA-Flow/common \
    -v /path/to/your/cloned/CGRA-Flow/web_ui:/WORK_REPO/CGRA-Flow/web_ui \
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

