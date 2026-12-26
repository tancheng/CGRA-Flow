# Simulation & Verification Guide

The Web UI tab **3. Simulation & Verification** checks a mapped kernel in three ways:

| Check | Engine | What it compares | Where it runs |
|---|---|---|---|
| **Zeonica Dataflow Simulation** | [sarchlab/zeonica](https://github.com/sarchlab/zeonica) (cycle-accurate, Go) | Final shared memory + return value of the Neura-mapped kernel vs. a native C/C++ Golden run | Local Docker **and** Online Demo |
| **Mapped Kernel RTL Verification** | VectorCGRA `CgraRTL` (Verilator, falls back to PyMTL3 sim) | Same memory image + return value, executed on the generated RTL | Local Docker only |
| **Pytest Suite** | pytest + PyMTL3 | Built-in CGRA-Flow / VectorCGRA regression tests (independent of the mapped kernel) | Local Docker and Online Demo |

Simulation and RTL verification both use the kernel and architecture you mapped in **2. Mapping**: a built-in benchmark (e.g. `fir`), several benchmarks selected together, or an uploaded `.c` / `.cpp` file.

---

## 1. How a mapped kernel is checked

```mermaid
flowchart LR
    SRC["C/C++ kernel"] --> NEURA["Neura compile + map"]
    NEURA --> YAML["tmp-generated-instructions.yaml"]
    SRC --> IR["kernel-full.ll"]
    IR --> SPEC["Infer signature + build memory image"]
    YAML --> PATCH["Patch ptrN / valN with base addresses / scalar values"]
    SPEC --> PATCH
    SPEC --> GOLDEN["Native C/C++ Golden (clang, -fwrapv)"]
    PATCH --> ZEO["Zeonica simulation + trace"]
    PATCH --> RTL["VectorCGRA CgraRTL (ScriptFactory)"]
    GOLDEN --> CMP["Compare memory, guard words, return value"]
    ZEO --> CMP
    RTL --> CMP
```

1. **Signature inference**: `common/kernel_runner.py` reads the kernel's `define` line in `kernel-full.ll` (C++ names are demangled) to find pointer and scalar arguments.
2. **Memory image**: each pointer argument gets its own array in one word-addressed shared memory, separated by guard words (`0x13572468`). Any write to a guard word is reported as a stray write.
3. **Argument patching**: symbolic operands in the mapped YAML are replaced with concrete values: `ptrN` with the base address of an array and `valN` with a scalar, where N is the position of the argument.
4. **Golden**: the original source is compiled natively and run on the same memory image.
5. **Comparison**: every array word, every guard word, and the return value must match. The UI shows `PASS vs C Golden` or the first mismatching words.

### Custom inputs

Inputs are generated automatically (32 words per array by default). To set your own, click **Inputs** in the Zeonica panel and paste JSON, e.g. for `int my_axpy(const int* a, const int* b, int* out, int alpha)`:

```json
{
  "array_len": 8,
  "args": [
    {"values": [1, 2, 3, 4, 5, 6, 7, 8]},
    {"values": [10, 20, 30, 40, 50, 60, 70, 80]},
    {"values": [0, 0, 0, 0, 0, 0, 0, 0]},
    {"value": 3}
  ]
}
```

### Requirements for uploaded kernels

- Upload `.c` or `.cpp` source. MLIR-only uploads can be mapped, but they cannot be simulated or verified because there is no source to build the Golden from.
- Arrays are modelled as 32-bit integer words.
- On the shared Online Demo runner, uploaded C/C++ is **not executed** natively (it is only compiled to LLVM IR to read the signature). Zeonica still simulates the mapped kernel and shows the trace, but the Golden comparison is skipped. Built-in benchmarks get the full Golden comparison online.

---

## 2. Zeonica Dataflow Simulation

Click **Run Simulation** in the top-left panel of tab 3.

- **Summary chips**: PASS/MISMATCH vs C Golden, array size, compiled II, total cycles, simulation time, return value, and guard-word status.
- **Cycle-by-Cycle Execution Trace**: play, pause, step, or scrub through the simulated cycles. Each PE shows the opcode it fires in that cycle; arrows show values moving between PEs. The Web UI runs `zeonica-runner` with its default limit of 6,000 trace events (instruction and data-movement records, not cycles; `--max-trace-events` when run by hand). A run that produces more stops recording at that point: the trace JSON sets `"truncated": true`, and the viewer shows nothing after the last recorded event without any warning. The summary chips (cycles, PASS/MISMATCH) still cover the whole run.
- **Shared Memory vs C Golden**: expected and simulated values of each array (`out` marks arrays the kernel writes).

> [!NOTE]
> The **2. Mapping** animation shows the compiler's static modulo schedule (one steady-state iteration of `II` cycles). The Zeonica trace is the real dynamic execution: prologue cycles, operations that only start after `invalid_iterations`, memory latency, and the epilogue are all visible. The two views are not expected to match cycle for cycle.

**Measured runs** (local Docker, 4×4 mesh, 32-bit):

| Kernel | Compiled II | Zeonica cycles | Simulation time | Result |
|---|---|---|---|---|
| `fir` (built-in) | — | 362 | 36 ms | PASS, 0 mismatched words |
| `my_axpy.cpp` (uploaded) | 6 | 114 | 26 ms | PASS, 0 mismatched words |

The Zeonica runner is a static Go binary (`tools/zeonica_runner/main.go`, prebuilt as `/usr/local/bin/zeonica-runner` in the Docker image) and uses under 30 MB of RAM.

---

## 3. Verification (Run Tests)

**Run Tests** starts two checks at once and shows them in separate boxes.

### Mapped Kernel RTL Verification (VectorCGRA vs C Golden)

Every successfully mapped kernel gets its own row. Each kernel is translated to configuration packets by `VectorCGRA/validation/script_generator.py`, loaded into `CgraRTL`, executed until its `RETURN`, and read back for comparison with the Golden.

- **Backend**: `auto` uses Verilator when it is available and caches the compiled model per array size under `build/web_ui/verilator_cache` (shared across jobs, protected by a file lock). If Verilator is missing or the build fails, it falls back to pure-Python PyMTL3 simulation. The row then shows an orange **PyMTL3 (fallback)** chip; hover or focus it to see the reason.
- **Diagonal ports (KingMesh)**: if any operand uses `NORTHWEST`/`NORTHEAST`/`SOUTHEAST`/`SOUTHWEST`, the runner builds an 8-port `"KingMesh"` `CgraRTL` and passes `num_tile_ports=8` to `script_generator.py`; otherwise it builds a 4-port `"Mesh"`. The Verilator cache keeps the two apart. Measured on 4×4 KingMesh mappings (pure-Python RTL vs Golden): fir, relu, axpy and gemv PASS.
- **Links between non-adjacent tiles (express links)**: add them in the Design tab (select a PE → *Custom Links*). Neura names their ports `X<dx>Y<dy>` (e.g. `X2Y0` = two tiles east). If any operand uses such a port, the runner builds the fabric from the job's `architecture.yaml` with `CgraTemplateRTL` (8 ports per tile) and hands `script_generator.py` each tile's port map, so `X2Y0` lands on the port VectorCGRA gave that link. The fabric matches the generated design: a Ring is built as a Mesh (VectorCGRA has no ring inside a CGRA, and Neura's ring is a subset of the mesh) and disabled tiles are left out. The data width is the one the mapping was exported with.
  - *Limits*: express kernels that use `GEP_2D` cannot be verified on RTL yet (the runner stops with `GEP_2D is not supported on architectures with express links yet.`). Zeonica simulation does not know `X<dx>Y<dy>` ports, so use RTL verification for express mappings.
- **Ports per tile**: a tile has at most 8 ports; the architecture's *max ports per tile* (`maxPortsPerTile`, exported as `max_ports_per_tile`, default 8) can lower that. A tile uses one port per distinct neighbor offset it links to (in either direction), and the cardinal ports that face the CGRA edge are reserved (W on column 0, E on the last column, S on row 0, N on the last row). Going over the limit is an error in the UI (the *Add* button is disabled), at yaml export, in Neura (`Failed to get architecture.`) and in VectorCGRA's `ArchParser`, all with the same message: `Tile (x, y) needs N ports, but a tile has M (edge-facing cardinal ports are reserved): ...` (M is the limit).
- **Runtime**: pure-Python simulation of a 4×4 `CgraRTL` takes about 2.5–6 minutes per kernel on a laptop. Use a 2×2 array for quick checks.
- **Measured run**: `my_axpy.cpp` on 4×4 — PASS, 0 mismatched words, return value 180, 296 cycles to `RETURN`.

### Pytest Suite

Built-in regression tests, shown with per-suite status and timing. In the Local Web UI these are `test/test_cgra_param.py`, `test/test_arch_yaml.py`, `test/test_neura_compiler.py`, and `VectorCGRA/multi_cgra/test/MeshMultiCgraTemplateRTL_test.py`. They do not depend on the mapped kernel.

---

## 4. Job API (Local Web UI)

The UI submits jobs through `POST /api/db/query`. Scripts can use the same API:

```json
{
  "table": "jobs", "op": "insert", "single": true,
  "payload": {
    "project_id": "local-default",
    "type": "simulate",
    "status": "queued",
    "info": {
      "benchmark": "fir",
      "enable_trace": true,
      "inputs": null
    }
  }
}
```

| Job type | Main `info` fields | Result fields |
|---|---|---|
| `simulate` | `mapping_job_id`, `benchmark`, `inputs`, `enable_trace` | `passed`, `cycles`, `sim_wall_seconds`, `comparison`, `traceUrl` |
| `verify_kernel_rtl` | `mapping_job_id`, `benchmarks` (list) or `benchmark`, `inputs`, `max_cycles`, `backend` (`auto` / `verilator` / `sim`) | per-kernel `cases[]` with `status`, `backend`, `fallback_reason`, `cycles`, `comparison` |

`mapping_job_id` is optional: leave it out to use the latest successful mapping. An explicitly requested `mapping_job_id` or `benchmark` that does not exist (or did not map successfully) is rejected instead of silently checking a different kernel.

---

## 5. AI Assistant Agent Loop

In the Design tab's **AI Assistant** panel, turn on **Agent Loop** to let the model call workspace tools in a bounded loop (at most 5 tool calls, with a Stop button):

| Tool | Action |
|---|---|
| `apply_architecture` | Update CGRA rows/columns, multi-CGRA grid, memory, and FU types on the canvas |
| `set_custom_kernel` | Load a C/C++ kernel written or edited by the model |
| `run_mapping` | Save the project, map the kernel(s), and return `compiled_ii`, `rec_mii`, `res_mii` |
| `run_zeonica_simulation` | Simulate the mapped kernel and return PASS/FAIL, cycles, and mismatches |

Each tool call and its result appear in the chat. The model also receives the current architecture and latest mapping results as context.
