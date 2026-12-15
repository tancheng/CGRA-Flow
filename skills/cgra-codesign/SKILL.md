---
name: cgra-codesign
description: Hardware/software co-design for spatial dataflow CGRAs using CGRA-Flow MCP tools (Neura mapping, VectorCGRA PyMTL3 RTL generation & tests, CACTI/Yosys/OpenSTA synthesis, and OpenROAD physical layout).
---

# CGRA-Flow Co-Design Playbook

Use this skill when designing, optimizing, or evaluating Coarse-Grained Reconfigurable Architectures (CGRAs) and C/C++/MLIR kernels through the `cgra-flow` MCP server.

## 1. Multi-Fidelity Search Strategy (Always Follow)

Never jump straight to synthesis or layout inside an inner search loop. Progress strictly from fast to slow fidelity:

1. **Stage 1 — Fast Loop (seconds): Architecture & Kernel Iteration**
   - Inspect current state via `get_project` (or `list_projects`).
   - Validate candidate architectures with `update_architecture(..., validate_only=True)` before saving, or save directly so the user can watch live updates in the Web UI (`http://localhost:8080`).
   - Run `run_mapping` on target benchmarks (`fir`, `bicg`, `histogram`, `relu`, `axpy`, `fft`, `gemm`, `gemv`, `spmv`) or a custom C/C++/MLIR kernel via `custom_kernel`.
   - Call `inspect_mapping_diagnostics(job_id)` to analyze bottlenecks (`compiled_ii`, `rec_mii`, `res_mii`, opcode histogram, active tiles).

2. **Stage 2 — Medium Loop (minutes): RTL Verification & PPA**
   - Only for top Pareto candidates from Stage 1, submit asynchronous jobs in order via `submit_hardware_job` and poll with `get_job_status`:
     1. `verilog-generation` (PyMTL3 → SystemVerilog)
     2. `run_tests` (VectorCGRA pytest verification)
     3. `synthesis` (CACTI SPM + Yosys + OpenSTA → `tileArea`, `tilePower`, `spmArea`, `spmPower`)

3. **Stage 3 — Slow Loop (hours): Physical Layout**
   - **NEVER** run `layout` (OpenROAD) automatically in a search loop.
   - Only submit `layout` once for a final user-approved candidate, and warn the user that 2×2+ routing can take 7–40 hours and up to ~100 GB RAM.

## 2. Diagnosing Bottlenecks (Hardware vs. Software Co-Design)

Always check `compiled_ii` against `rec_mii` (recurrence minimum II) and `res_mii` (resource minimum II):

- **Recurrence-bound (`compiled_ii == rec_mii` and `rec_mii > res_mii`)**:
  - Adding more PEs or FUs will **not** improve throughput.
  - Transform the **software kernel** via `custom_kernel` (e.g., loop unrolling, tree reduction, scalar replacement, breaking loop-carried dependencies).
- **Resource-bound (`compiled_ii == res_mii` and `res_mii >= rec_mii`)**:
  - Inspect `opcode_histogram` and `instructions_per_tile` from `inspect_mapping_diagnostics`.
  - Add only the bottleneck FU type (`mul`, `fadd`, `fmul`, `mem`, etc.) to specific tiles rather than enabling all FUs uniformly.
- **Routing/Register-bound (`compiled_ii > max(rec_mii, res_mii)` or mapping fails)**:
  - Re-enable pruned `PEConnections` / `link_overrides`, switch `intraTopology` (e.g., `Mesh` → `KingMesh`), or increase `configMemoryEntries`.
- **Optimal throughput (`compiled_ii == 1`)**:
  - Switch to **area/power pruning**: disable unused FUs on idle tiles, prune redundant links, or shrink `dataBitwidth` / `configMemoryEntries` / `totalSramKb`, re-running `run_mapping` after each prune to verify `compiled_ii` does not regress.

## 3. Architecture Editing Rules

- Keep the Portal canonical structure `{"architecture": { ... }}` with `multiCgraRows`, `multiCgraColumns`, `dataBitwidth`, `vectorLanes`, `totalSramKb`, `CGRAs`, and `PEConnections`.
- Every `update_architecture` call validates against **both** `portal_arch_to_neura_yaml` and `portal_arch_to_vector_cgra_yaml`; fix any schema errors immediately before running mapping.
- Remember that saving to `local-default` (or the user's active project) updates the local Web UI in real time; create a new `project_id` (e.g., `codesign-exp-1`) if the user wants to keep `local-default` untouched.

## 4. Reporting Co-Design Results

Use `compare_experiments` to assemble a clean Pareto summary table comparing baseline vs. co-designed candidates across:
- `compiled_ii` (`rec_mii` / `res_mii`)
- `tileArea` (mm²) & `tilePower` (mW)
- `spmArea` & `spmPower`
- Concrete hardware changes (topology, heterogeneous FUs, pruned links) and software changes (kernel transformations).
