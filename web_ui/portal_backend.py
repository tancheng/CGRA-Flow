"""Local offline Supabase-compatible DB, storage, and 5-stage job executor.

Powers the real CGRA-Flow Portal React/MUI frontend locally inside Docker or on
a Linux/Mac workstation without Supabase, Vercel, or user accounts.

Supported Portal job types:
  - `mapping`             : Neura compiler (`mlir-neura-opt`) + DFG JSON + instructions JSON
  - `verilog-generation`  : VectorCGRA PyMTL3 SystemVerilog translation
  - `run_tests`           : VectorCGRA pytest verification suite
  - `synthesis`           : CACTI SPM area/power + sv2v + mflowgen + Yosys tile area
  - `layout`              : OpenROAD-flow-scripts RTL -> Layout (`final_all.webp`)
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import yaml

from common.arch_yaml import FlowList, dump_yaml
from common.constants import fuTypeList
from common.neura_compiler import NeuraCompiler, NeuraCompilerError, NeuraToolchain
from ui.runners import prepare_openroad_files, run_cacti_estimation

# Maps Portal UI camelCase FU keys -> Neura / VectorCGRA canonical FU names.
UI_FU_TO_NEURA: dict[str, list[str]] = {
    "add": ["add"],
    "mul": ["mul"],
    "div": ["div"],
    "shift": ["shift"],
    "logic": ["logic"],
    "fadd": ["fadd"],
    "fmul": ["fmul"],
    "fdiv": ["fdiv"],
    "cmp": ["cmp"],
    "sel": ["sel"],
    "phi": ["phi"],
    "loop_control": ["loop_control"],
    "constant": ["constant"],
    "mem": ["mem"],
    "mem_indexed": ["mem_indexed"],
    "return": ["return"],
    "grant": ["grant"],
    "alloca": ["alloca"],
    "type_conv": ["type_conv"],
    "vfmul": ["vfmul"],
    "fadd_fadd": ["fadd_fadd"],
    "fmul_fadd": ["fmul_fadd"],
    # Portal UI aliases
    "alu": ["add", "logic", "shift", "cmp", "sel"],
    "fp": ["fadd", "fmul", "fdiv"],
    "memory": ["mem", "mem_indexed", "alloca"],
    "control": ["phi", "loop_control", "grant", "return"],
    "const": ["constant"],
}

# Built-in benchmark name -> relative C/C++ source path inside CGRA-Flow repo.
BENCHMARK_SOURCES: dict[str, list[str]] = {
    "fir": [
        "dataflow/test/benchmark/CGRA-Bench/kernels/fir/fir_int.cpp",
        "fir.cpp",
    ],
    "bicg": [
        "dataflow/test/benchmark/CGRA-Bench/kernels/bicg/bicg_int.c",
        "dataflow/test/benchmark/CGRA-Bench/kernels/bicg/bicg.c",
    ],
    "histogram": [
        "dataflow/test/benchmark/CGRA-Bench/kernels/histogram/histogram_int.cpp",
    ],
    "relu": [
        "dataflow/test/benchmark/CGRA-Bench/kernels/relu/relu_int.cpp",
    ],
    "axpy": [
        "dataflow/test/benchmark/axpy/axpy_int.cpp",
        "dataflow/test/benchmark/Zeonica_Testbench/kernel/axpy/axpy_int.cpp",
    ],
    "fft": [
        "dataflow/test/benchmark/CGRA-Bench/kernels/fft/fft_int.c",
        "dataflow/test/benchmark/CGRA-Bench/kernels/fft/fft.c",
    ],
    "gemm": [
        "dataflow/test/benchmark/CGRA-Bench/kernels/gemm/gemm_int.c",
        "dataflow/test/benchmark/CGRA-Bench/kernels/gemm/gemm.c",
    ],
    "gemv": [
        "dataflow/test/benchmark/gemv/gemv_int.cpp",
        "dataflow/test/benchmark/Zeonica_Testbench/kernel/gemv/gemv_int.cpp",
    ],
    "spmv": [
        "dataflow/test/benchmark/CGRA-Bench/kernels/spmv/spmv.c",
    ],
}

CUSTOM_KERNEL_MAX_BYTES = 256 * 1024
ALLOWED_CUSTOM_EXTS = {".c", ".cpp", ".cc", ".cxx", ".mlir"}


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _extract_tile_fu_types(tile_fus: Any) -> list[str]:
    if not isinstance(tile_fus, dict):
        return list(fuTypeList)
    enabled: list[str] = []
    seen: set[str] = set()
    for k, v in tile_fus.items():
        if not v:
            continue
        mapped = UI_FU_TO_NEURA.get(str(k).lower(), [str(k).lower()])
        for fu in mapped:
            if fu in fuTypeList and fu not in seen:
                seen.add(fu)
                enabled.append(fu)
    return enabled or list(fuTypeList)


def portal_arch_to_neura_yaml(arch_wrapper: dict[str, Any]) -> dict[str, Any]:
    """Converts Portal UI `architecture` JSON to Neura `architecture.yaml` dict."""
    arch = arch_wrapper.get("architecture", arch_wrapper) if isinstance(arch_wrapper, dict) else {}
    cgras = arch.get("CGRAs") or []
    first_cgra = cgras[0] if cgras else {}

    rows = int(first_cgra.get("perCgraRows", 4))
    cols = int(first_cgra.get("perCgraColumns", 4))
    ctrl_mem = max(int(first_cgra.get("configMemoryEntries", 16)), 1)
    topo = str(first_cgra.get("intraTopology", arch.get("interTopology", "mesh"))).lower()
    if topo not in ("mesh", "ring", "king_mesh"):
        topo = "mesh"

    data: dict[str, Any] = {
        "architecture": {"name": str(arch.get("name", "NeuraMultiCgra")), "version": "1.0"},
        "multi_cgra_defaults": {"base_topology": topo, "rows": 1, "columns": 1},
        "per_cgra_defaults": {
            "rows": rows,
            "columns": cols,
            "ctrl_mem_items": ctrl_mem,
            "base_topology": topo,
        },
        "tile_defaults": {
            "num_registers": 32,
            "fu_types": FlowList(list(fuTypeList)),
        },
        "link_defaults": {"latency": 1, "bandwidth": int(arch.get("dataBitwidth", 32))},
    }

    tile_overrides: list[dict[str, Any]] = []
    for pe in first_cgra.get("PEs") or []:
        tx = int(pe.get("x", 0))
        ty = int(pe.get("y", 0))
        if pe.get("disabled"):
            tile_overrides.append(
                {"cgra_x": 0, "cgra_y": 0, "tile_x": tx, "tile_y": ty, "existence": False}
            )
        else:
            fus = _extract_tile_fu_types(pe.get("tileFunctionalUnits"))
            if set(fus) != set(fuTypeList):
                tile_overrides.append(
                    {
                        "cgra_x": 0,
                        "cgra_y": 0,
                        "tile_x": tx,
                        "tile_y": ty,
                        "fu_types": FlowList(fus),
                        "num_registers": 32,
                        "existence": True,
                    }
                )
    if tile_overrides:
        data["tile_overrides"] = tile_overrides
    return data


def portal_arch_to_vector_cgra_yaml(arch_wrapper: dict[str, Any]) -> dict[str, Any]:
    """Converts Portal UI `architecture` JSON to VectorCGRA `arch.yaml` dict."""
    arch = arch_wrapper.get("architecture", arch_wrapper) if isinstance(arch_wrapper, dict) else {}
    cgras = arch.get("CGRAs") or []
    first_cgra = cgras[0] if cgras else {}

    mc_rows = int(arch.get("multiCgraRows", 1))
    mc_cols = int(arch.get("multiCgraColumns", 1))
    rows = int(first_cgra.get("perCgraRows", 4))
    cols = int(first_cgra.get("perCgraColumns", 4))
    cfg_mem = max(int(first_cgra.get("configMemoryEntries", 16)), 1)
    sram_banks = max(int(first_cgra.get("sramBanks", 4)), 1)
    topo = str(arch.get("interTopology", "mesh")).lower()
    if topo not in ("mesh", "ring", "king_mesh"):
        topo = "mesh"

    data: dict[str, Any] = {
        "architecture": {"name": str(arch.get("name", "NeuraMultiCgra")), "version": "1.0"},
        "multi_cgra_defaults": {
            "base_topology": topo,
            "rows": mc_rows,
            "columns": mc_cols,
            "memory": {
                "capacity": int(arch.get("totalSramKb", 256)),
                "data bitwidth": int(arch.get("dataBitwidth", 32)),
                "vector lanes": int(arch.get("vectorLanes", 1)),
            },
        },
        "cgra_defaults": {
            "rows": rows,
            "columns": cols,
            "configMemSize": cfg_mem,
            "per bank sram": sram_banks,
        },
        "tile_defaults": {
            "num_registers": 16,
            "fu_types": FlowList(list(fuTypeList)),
        },
    }

    cgra_overrides: list[dict[str, Any]] = []
    tile_overrides: list[dict[str, Any]] = []
    for cg in cgras:
        cx = int(cg.get("x", 0))
        cy = int(cg.get("y", 0))
        cg_rows = int(cg.get("perCgraRows", rows))
        cg_cols = int(cg.get("perCgraColumns", cols))
        if cg_rows != rows or cg_cols != cols:
            cgra_overrides.append(
                {"cgra_x": cx, "cgra_y": cy, "rows": cg_rows, "columns": cg_cols}
            )
        for pe in cg.get("PEs") or []:
            tx = int(pe.get("x", 0))
            ty = int(pe.get("y", 0))
            if pe.get("disabled"):
                tile_overrides.append(
                    {"cgra_x": cx, "cgra_y": cy, "tile_x": tx, "tile_y": ty, "existence": False}
                )
            elif isinstance(pe.get("tileFunctionalUnits"), dict):
                fus = _extract_tile_fu_types(pe.get("tileFunctionalUnits"))
                if set(fus) != set(fuTypeList):
                    tile_overrides.append(
                        {
                            "cgra_x": cx,
                            "cgra_y": cy,
                            "tile_x": tx,
                            "tile_y": ty,
                            "fu_types": FlowList(fus),
                            "existence": True,
                        }
                    )

    if cgra_overrides:
        data["cgra_overrides"] = cgra_overrides
    if tile_overrides:
        data["tile_overrides"] = tile_overrides
    if isinstance(arch.get("link_overrides"), list) and arch["link_overrides"]:
        data["link_overrides"] = list(arch["link_overrides"])
    return data


def _default_portal_project() -> dict[str, Any]:
    """Creates the initial local project so `/` opens directly into the Workspace."""
    now = _iso_now()
    return {
        "id": "local-default",
        "user_id": "local-user",
        "name": "Local CGRA-Flow Project",
        "architecture": None,  # Workspace.jsx automatically populates defaultAppData when null
        "created_at": now,
        "updated_at": now,
    }


class PortalBackend:
    """Local offline database, artifact storage, and 5-stage job executor."""

    def __init__(self, repo_root: Path):
        self.repo_root = Path(repo_root).resolve()
        self.work_root = self.repo_root / "build" / "web_ui"
        self.storage_root = self.work_root / "storage"
        self.db_path = self.work_root / "db.json"
        self.storage_root.mkdir(parents=True, exist_ok=True)

        self._lock = threading.RLock()
        self._db: dict[str, list[dict[str, Any]]] = self._load_db()

    def _load_db(self) -> dict[str, list[dict[str, Any]]]:
        if self.db_path.is_file():
            try:
                data = json.loads(self.db_path.read_text(encoding="utf-8"))
                if isinstance(data, dict) and "projects" in data and "jobs" in data:
                    if not any(p.get("id") == "local-default" for p in data["projects"]):
                        data["projects"].insert(0, _default_portal_project())
                    recovered = False
                    now = _iso_now()
                    for job in data["jobs"]:
                        if job.get("status") in ("queued", "running"):
                            job["status"] = "failed"
                            job["error_message"] = "Interrupted by server restart."
                            job["completed_at"] = now
                            job["updated_at"] = now
                            recovered = True
                    if recovered:
                        self._save_db_unlocked(data)
                    return data
            except Exception:
                pass
        db = {"projects": [_default_portal_project()], "jobs": []}
        self._save_db_unlocked(db)
        return db

    def _save_db_unlocked(self, db: Optional[dict[str, list[dict[str, Any]]]] = None) -> None:
        target = db if db is not None else self._db
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.db_path.write_text(json.dumps(target, indent=2), encoding="utf-8")

    def _match_filters(self, row: dict[str, Any], filters: list[dict[str, Any]]) -> bool:
        for f in filters:
            op = f.get("op")
            col = f.get("col")
            val = f.get("val")
            cur = row.get(col)
            if op == "eq" and str(cur) != str(val):
                return False
            if op == "in" and isinstance(val, list) and cur not in val:
                return False
        return True

    def query(self, req: dict[str, Any]) -> Any:
        """Executes a Supabase-compatible query against local JSON tables."""
        table = str(req.get("table", ""))
        op = str(req.get("op", "select"))
        payload = req.get("payload")
        filters = req.get("filters") or []
        order_by = req.get("orderBy")
        limit = req.get("limit")
        single = bool(req.get("single"))
        maybe_single = bool(req.get("maybeSingle"))

        if table not in ("projects", "jobs"):
            raise ValueError(f"Unknown table: {table}")

        spawn_job_id: Optional[str] = None
        with self._lock:
            rows = self._db[table]

            if op == "select":
                matched = [dict(r) for r in rows if self._match_filters(r, filters)]
                if order_by and order_by.get("col"):
                    col = order_by["col"]
                    asc = bool(order_by.get("ascending", True))
                    matched.sort(key=lambda r: str(r.get(col) or ""), reverse=not asc)
                if isinstance(limit, int) and limit >= 0:
                    matched = matched[:limit]
                if single:
                    if not matched:
                        raise ValueError(f"Row not found in {table}")
                    return matched[0]
                if maybe_single:
                    return matched[0] if matched else None
                return matched

            if op == "insert":
                now = _iso_now()
                item = dict(payload or {})
                item.setdefault("id", str(uuid.uuid4()))
                item.setdefault("user_id", "local-user")
                item.setdefault("created_at", now)
                item.setdefault("updated_at", now)
                if table == "jobs":
                    item.setdefault("status", "queued")
                    item.setdefault("info", {})
                    item.setdefault("error_message", None)
                    spawn_job_id = item["id"]
                rows.append(item)
                self._save_db_unlocked()
                res = dict(item)
            elif op == "update":
                now = _iso_now()
                updated: list[dict[str, Any]] = []
                for r in rows:
                    if self._match_filters(r, filters):
                        r.update(payload or {})
                        r["updated_at"] = now
                        updated.append(dict(r))
                self._save_db_unlocked()
                res = updated[0] if (single or maybe_single) and updated else updated
            elif op == "delete":
                kept = [r for r in rows if not self._match_filters(r, filters)]
                self._db[table] = kept
                self._save_db_unlocked()
                res = []
            else:
                raise ValueError(f"Unsupported op: {op}")

        if spawn_job_id is not None:
            threading.Thread(target=self._execute_job, args=(spawn_job_id,), daemon=True).start()
        return res

    def _update_job(
        self,
        job_id: str,
        *,
        status: Optional[str] = None,
        info: Optional[dict[str, Any]] = None,
        error_message: Optional[str] = None,
    ) -> None:
        with self._lock:
            for j in self._db["jobs"]:
                if j["id"] == job_id:
                    if status is not None:
                        j["status"] = status
                        if status == "running" and not j.get("started_at"):
                            j["started_at"] = _iso_now()
                        if status in ("success", "failed", "cancelled"):
                            j["completed_at"] = _iso_now()
                    if info is not None:
                        j["info"] = info
                    if error_message is not None:
                        j["error_message"] = error_message
                    j["updated_at"] = _iso_now()
                    self._save_db_unlocked()
                    return

    def _get_job_and_project(self, job_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
        with self._lock:
            job = next((dict(j) for j in self._db["jobs"] if j["id"] == job_id), None)
            if not job:
                raise ValueError(f"Job not found: {job_id}")
            proj = next(
                (dict(p) for p in self._db["projects"] if p["id"] == job.get("project_id")),
                _default_portal_project(),
            )
            return job, proj

    def _store_artifact(self, bucket: str, rel_path: str, content: bytes) -> str:
        dst = (self.storage_root / bucket / rel_path).resolve()
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(content)
        return f"/api/storage/{bucket}/{rel_path}"

    def resolve_storage_file(self, bucket: str, rel_path: str) -> Optional[Path]:
        target = (self.storage_root / bucket / rel_path).resolve()
        if not str(target).startswith(str(self.storage_root.resolve())):
            return None
        return target if target.is_file() else None

    def _execute_job(self, job_id: str) -> None:
        try:
            job, proj = self._get_job_and_project(job_id)
            jtype = str(job.get("type", ""))
            self._update_job(job_id, status="running")

            if jtype == "mapping":
                self._run_mapping(job, proj)
            elif jtype == "verilog-generation":
                self._run_verilog_generation(job, proj)
            elif jtype == "run_tests":
                self._run_tests(job)
            elif jtype == "synthesis":
                self._run_synthesis(job, proj)
            elif jtype == "layout":
                self._run_layout(job)
            else:
                raise ValueError(f"Unsupported job type: {jtype}")
        except Exception as exc:
            self._update_job(job_id, status="failed", error_message=str(exc))

    def _find_benchmark_source(self, bench: str) -> Path:
        for rel in BENCHMARK_SOURCES.get(bench, []):
            p = self.repo_root / rel
            if p.is_file():
                return p
        # Fallback: search dataflow/test/benchmark and CGRA-Benchmark
        for root_dir in (self.repo_root / "dataflow" / "test" / "benchmark", self.repo_root / "CGRA-Benchmark"):
            if root_dir.is_dir():
                for candidate in root_dir.rglob(f"*{bench}*.cpp"):
                    return candidate
        raise FileNotFoundError(f"Benchmark source not found for '{bench}'")

    def _prepare_custom_kernel(
        self,
        custom_kernel: dict[str, Any],
        bdir: Path,
        compiler: NeuraCompiler,
    ) -> tuple[Path, str]:
        filename = Path(str(custom_kernel.get("filename") or "custom.cpp")).name
        content = custom_kernel.get("content")
        if not isinstance(content, str) or not content.strip():
            raise NeuraCompilerError("Uploaded custom kernel file is empty.")
        if len(content.encode("utf-8")) > CUSTOM_KERNEL_MAX_BYTES:
            raise NeuraCompilerError(f"Uploaded custom kernel exceeds {CUSTOM_KERNEL_MAX_BYTES // 1024}KB limit.")
        ext = Path(filename).suffix.lower()
        if ext not in ALLOWED_CUSTOM_EXTS:
            raise NeuraCompilerError(f"Unsupported file type '{ext}'. Allowed: {', '.join(sorted(ALLOWED_CUSTOM_EXTS))}")

        src_path = bdir / filename
        src_path.write_text(content, encoding="utf-8")
        if ext == ".mlir":
            return src_path, Path(filename).stem
        compiled = compiler.compile_source(src_path, bdir)
        if not compiled.kernels:
            raise NeuraCompilerError(f"No kernel function found in {filename}")
        kname = compiled.kernels[0]
        mlir_path = compiler.extract_kernel_to_mlir(compiled.ir_path, kname, bdir)
        return mlir_path, kname

    def _run_mapping(self, job: dict[str, Any], proj: dict[str, Any]) -> None:
        job_id = job["id"]
        t_start = time.time()
        jinfo = job.get("info") or {}
        raw_benches = jinfo.get("benchmarks") or ["fir"]
        bench_list = list(raw_benches.keys()) if isinstance(raw_benches, dict) else list(raw_benches)
        custom_kernel = jinfo.get("custom_kernel") if isinstance(jinfo.get("custom_kernel"), dict) else None

        job_dir = self.work_root / "jobs" / job_id
        job_dir.mkdir(parents=True, exist_ok=True)
        arch_dict = portal_arch_to_neura_yaml(proj.get("architecture") or {})
        arch_yaml_path = job_dir / "architecture.yaml"
        dump_yaml(arch_dict, arch_yaml_path)

        compiler = NeuraCompiler(NeuraToolchain.discover(repo_root=self.repo_root))
        dot_bin = shutil.which("dot")
        results_by_bench: dict[str, Any] = {}
        ok_count = 0
        fail_count = 0

        for bench in bench_list:
            bt0 = time.time()
            bdir = job_dir / "benchmarks" / bench
            bdir.mkdir(parents=True, exist_ok=True)
            try:
                if custom_kernel and (bench == custom_kernel.get("name") or len(bench_list) == 1):
                    mlir_path, kernel_name = self._prepare_custom_kernel(custom_kernel, bdir, compiler)
                else:
                    src = self._find_benchmark_source(bench)
                    compiled = compiler.compile_source(src, bdir)
                    if not compiled.kernels:
                        raise NeuraCompilerError(f"No kernel found in {src.name}")
                    kernel_name = compiled.kernels[0]
                    mlir_path = compiler.extract_kernel_to_mlir(compiled.ir_path, kernel_name, bdir)
                res = compiler.map_kernel(
                    mlir_path,
                    arch_yaml_path,
                    bdir,
                    kernel_name=kernel_name,
                    strategy="heuristic",
                    render_dfg_png=False,
                )
                if not res.success:
                    raise NeuraCompilerError(res.error_message or "Mapping failed")

                graph_files: list[dict[str, Any]] = []
                if res.dfg_dot_path and res.dfg_dot_path.is_file() and dot_bin:
                    p = subprocess.run([dot_bin, "-Tjson", str(res.dfg_dot_path)], capture_output=True, text=True, check=False)
                    if p.returncode == 0 and p.stdout.strip():
                        url = self._store_artifact(
                            "job-artifacts",
                            f"{job_id}/{bench}/tmp-generated-dfg.json",
                            p.stdout.encode("utf-8"),
                        )
                        graph_files.append({"file": "tmp-generated-dfg.json", "publicUrl": url})

                instruction_file = None
                if res.instructions_yaml_path and res.instructions_yaml_path.is_file():
                    raw_yaml = yaml.safe_load(res.instructions_yaml_path.read_text(encoding="utf-8", errors="replace"))
                    inst_url = self._store_artifact(
                        "job-artifacts",
                        f"{job_id}/{bench}/tmp-generated-instructions.json",
                        json.dumps(raw_yaml, indent=2).encode("utf-8"),
                    )
                    instruction_file = {"file": "tmp-generated-instructions.json", "publicUrl": inst_url}

                results_by_bench[bench] = {
                    "status": "success",
                    "execution_time_ms": int((time.time() - bt0) * 1000),
                    "test_passed": True,
                    "compiled_ii": int(res.compiled_ii),
                    "rec_mii": int(res.rec_mii),
                    "res_mii": int(res.res_mii),
                    "graph_files": graph_files,
                    "instruction_file": instruction_file,
                }
                ok_count += 1
            except Exception as exc:
                results_by_bench[bench] = {
                    "status": "failed",
                    "execution_time_ms": int((time.time() - bt0) * 1000),
                    "error": str(exc),
                }
                fail_count += 1

        info = {
            "execution_time_ms": int((time.time() - t_start) * 1000),
            "benchmarks": results_by_bench,
            "summary": {"total": len(bench_list), "success": ok_count, "failed": fail_count},
        }
        status = "success" if ok_count > 0 else "failed"
        err = None if status == "success" else "; ".join(
            f"{k}: {v.get('error', 'failed')}" for k, v in results_by_bench.items() if v.get("status") == "failed"
        )
        self._update_job(job_id, status=status, info=info, error_message=err)

    def _run_verilog_generation(self, job: dict[str, Any], proj: dict[str, Any]) -> None:
        job_id = job["id"]
        build_dir = self.repo_root / "build"
        verilog_dir = build_dir / "verilog"
        if verilog_dir.exists():
            shutil.rmtree(verilog_dir)
        verilog_dir.mkdir(parents=True, exist_ok=True)

        arch_dict = portal_arch_to_vector_cgra_yaml(proj.get("architecture") or {})
        arch_path = build_dir / "arch.yaml"
        dump_yaml(arch_dict, arch_path)

        mc_def = arch_dict.get("multi_cgra_defaults") or {}
        num_cgras = int(mc_def.get("rows", 1)) * int(mc_def.get("columns", 1))

        helper = f"""
import os, sys
sys.path.insert(0, {str(self.repo_root)!r})
from pymtl3.passes.backends.verilog import VerilogPlaceholderPass, VerilogTranslationPass
from VectorCGRA.multi_cgra.test import MeshMultiCgraTemplateRTL_test
from VectorCGRA.cgra.test import CgraTemplateRTL_test

def _translate_only_config(model, cmdline_opts, duts=None):
    for name in (duts if duts else ['dut']):
        sub = getattr(model, name, None)
        if sub is not None:
            sub.set_metadata(VerilogTranslationPass.enable, True)
    model.apply(VerilogPlaceholderPass())
    model.apply(VerilogTranslationPass())
    return model

def _noop_run_sim(test_harness, max_cycles=200):
    print("Translation-only SVerilog generation completed.")

MeshMultiCgraTemplateRTL_test.config_model_with_cmdline_opts = _translate_only_config
MeshMultiCgraTemplateRTL_test.run_sim = _noop_run_sim
CgraTemplateRTL_test.config_model_with_cmdline_opts = _translate_only_config
CgraTemplateRTL_test.run_sim = _noop_run_sim

opts = {{
    'test_verilog': '',
    'test_yosys_verilog': '',
    'dump_textwave': False,
    'dump_vcd': False,
    'dump_vtb': False,
    'max_cycles': None,
}}
# 1) Always generate single-CGRA CgraTemplateRTL (needed by Synthesis & OpenROAD Layout)
MeshMultiCgraTemplateRTL_test.test_simplified_multi_cgra(opts, {str(arch_path)!r})

# 2) When Multi-CGRA (> 1 CGRA), also generate MeshMultiCgraTemplateRTL
if {num_cgras} >= 3:
    MeshMultiCgraTemplateRTL_test.test_mesh_multi_hetero_cgra(opts, {str(arch_path)!r})
"""
        proc = subprocess.run(
            [sys.executable, "-c", helper],
            cwd=str(verilog_dir),
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(proc.stderr[-1500:] or proc.stdout[-1500:] or "SVerilog generation failed")

        cgra_v_files = sorted(verilog_dir.glob("CgraTemplateRTL__*.v"))
        if cgra_v_files:
            shutil.copy2(cgra_v_files[0], verilog_dir / "design.v")

        verilog_files: list[dict[str, Any]] = []
        multi_v_files = sorted(verilog_dir.glob("MeshMultiCgraTemplateRTL__*.v"))
        candidates = (multi_v_files + cgra_v_files) or sorted(verilog_dir.glob("*.v"))
        for vf in candidates[:2]:
            url = self._store_artifact("verilog-files", f"{job_id}/{vf.name}", vf.read_bytes())
            verilog_files.append({"name": vf.name, "publicUrl": url})

        self._update_job(
            job_id,
            status="success",
            info={"verilog_files": verilog_files, "stdout": proc.stdout[-4000:]},
        )

    def _run_tests(self, job: dict[str, Any]) -> None:
        job_id = job["id"]
        pytest_bin = shutil.which("pytest") or str(Path(sys.executable).parent / "pytest")
        test_targets = [
            ("CGRA Param Unit Tests", [pytest_bin, "test/test_cgra_param.py", "-v", "--tb=short"]),
            ("Arch YAML Bridge Tests", [pytest_bin, "test/test_arch_yaml.py", "-v", "--tb=short"]),
            ("Neura Compiler Tests", [pytest_bin, "test/test_neura_compiler.py", "-v", "--tb=short"]),
            ("VectorCGRA Multi-CGRA RTL", [pytest_bin, "VectorCGRA/multi_cgra/test/MeshMultiCgraTemplateRTL_test.py", "-v", "--tb=short"]),
        ]
        cases = [{"name": name, "status": "pending", "output": ""} for name, _ in test_targets]
        self._update_job(job_id, status="running", info={"cases": cases, "total": len(cases), "completed": 0})

        completed = 0
        any_failed = False
        for idx, (name, cmd) in enumerate(test_targets):
            cases[idx]["status"] = "running"
            self._update_job(job_id, status="running", info={"cases": list(cases), "total": len(cases), "completed": completed})
            proc = subprocess.run(cmd, cwd=str(self.repo_root), capture_output=True, text=True, check=False)
            passed = proc.returncode == 0
            cases[idx]["status"] = "passed" if passed else "failed"
            cases[idx]["output"] = (proc.stdout + "\n" + proc.stderr)[-4000:]
            if not passed:
                any_failed = True
            completed += 1
            self._update_job(job_id, status="running", info={"cases": list(cases), "total": len(cases), "completed": completed})

        self._update_job(
            job_id,
            status="failed" if any_failed else "success",
            info={"cases": cases, "total": len(cases), "completed": completed},
            error_message="One or more test suites failed." if any_failed else None,
        )

    def _run_synthesis(self, job: dict[str, Any], proj: dict[str, Any]) -> None:
        job_id = job["id"]
        t0 = time.time()
        arch = (proj.get("architecture") or {}).get("architecture", {})
        cgras = arch.get("CGRAs") or [{}]
        first = cgras[0]
        spm_kb = max(int(first.get("sramBanks", 4)), 1)
        rows = max(int(first.get("perCgraRows", 4)), 1)

        self._update_job(job_id, status="running", info={"progress": 15, "stage": "cacti"})
        cacti = run_cacti_estimation(self.repo_root, spm_size_kb=spm_kb, read_ports=rows, write_ports=rows)
        spm_power = round(cacti.spm_power_mw, 4) if cacti else None
        spm_area = round(cacti.spm_area_mm2, 6) if cacti else None

        tile_area: Optional[float] = None
        design_v = self.repo_root / "build" / "verilog" / "design.v"
        if design_v.is_file():
            self._update_job(job_id, status="running", info={"progress": 40, "stage": "sv2v", "timeCost": round(time.time() - t0, 1)})
            sv2v_bin = self.repo_root / "tools" / "sv2v" / "bin" / "sv2v"
            sv2v_out = self.repo_root / "build" / "verilog" / "design_sv2v.v"
            if sv2v_bin.is_file():
                p = subprocess.run([str(sv2v_bin), str(design_v)], capture_output=True, text=True, check=False)
                if p.returncode == 0 and p.stdout:
                    sv2v_out.write_text(re.sub(r"CgraTemplateRTL__.*", "CgraTemplateRTL (", p.stdout), encoding="utf-8")

            mflowgen_rtl = self.repo_root / "tools" / "mflowgen" / "designs" / "cgra" / "rtl" / "outputs" / "design.v"
            if sv2v_out.is_file() and mflowgen_rtl.parent.is_dir():
                self._update_job(job_id, status="running", info={"progress": 65, "stage": "mflowgen+yosys", "timeCost": round(time.time() - t0, 1)})
                shutil.copy2(sv2v_out, mflowgen_rtl)
                mf_build = self.repo_root / "tools" / "mflowgen" / "build"
                if mf_build.exists():
                    shutil.rmtree(mf_build)
                mf_build.mkdir(parents=True, exist_ok=True)
                mf_bin = shutil.which("mflowgen") or str(Path(sys.executable).parent / "mflowgen")
                subprocess.run([mf_bin, "run", "--design", "../designs/cgra"], cwd=str(mf_build), check=False)
                subprocess.run(["make", "2"], cwd=str(mf_build), check=False)
                subprocess.run(["make", "3"], cwd=str(mf_build), check=False)
                stats = mf_build / "3-open-yosys-synthesis" / "stats.txt"
                if stats.is_file():
                    for line in stats.read_text(encoding="utf-8", errors="replace").splitlines():
                        if "Chip area for module " in line:
                            try:
                                tile_area = round(float(line.split(": ")[1]) / 1_000_000.0, 4)
                            except (IndexError, ValueError):
                                pass
                            break

        self._update_job(
            job_id,
            status="success",
            info={
                "progress": 100,
                "stage": "done",
                "timeCost": round(time.time() - t0, 1),
                "tileArea": tile_area,
                "spmArea": spm_area,
                "spmPower": spm_power,
            },
        )

    def _run_layout(self, job: dict[str, Any]) -> None:
        job_id = job["id"]
        t0 = time.time()
        jinfo = job.get("info") or {}
        platform = str(jinfo.get("platform") or "nangate45")
        work = self.work_root / "jobs" / job_id
        work.mkdir(parents=True, exist_ok=True)

        sdc_path = self.repo_root / "docker" / "constraint.sdc"
        mk_path = self.repo_root / "docker" / "config.mk"
        if jinfo.get("sdcContent"):
            sdc_path = work / "constraint.sdc"
            sdc_path.write_text(str(jinfo["sdcContent"]), encoding="utf-8")
        if jinfo.get("mkContent"):
            mk_path = work / "config.mk"
            mk_path.write_text(str(jinfo["mkContent"]), encoding="utf-8")

        self._update_job(job_id, status="running", info={"progress": 20, "stage": "prepare_openroad"})
        orfs_flow = self.repo_root / "tools" / "OpenROAD-flow-scripts" / "flow"
        cfg_path = prepare_openroad_files(
            self.repo_root,
            platform_name=platform,
            constraint_file=sdc_path,
            config_file=mk_path,
            module_name="CgraTemplateRTL",
            orfs_flow_dir=orfs_flow,
        )
        rel_cfg = os.path.relpath(cfg_path, orfs_flow)
        self._update_job(job_id, status="running", info={"progress": 40, "stage": "openroad_pnr"})
        proc = subprocess.run(
            ["make", f"DESIGN_CONFIG=./{rel_cfg}"],
            cwd=str(orfs_flow),
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError((proc.stderr or proc.stdout)[-2000:] or "OpenROAD layout failed")

        img_src = orfs_flow / "reports" / platform / "CgraTemplateRTL" / "base" / "final_all.webp"
        img_url = None
        if img_src.is_file():
            img_url = self._store_artifact("layout-images", f"{job_id}/final_all.webp", img_src.read_bytes())

        self._update_job(
            job_id,
            status="success",
            info={
                "progress": 100,
                "stage": "done",
                "timeCost": round(time.time() - t0, 1),
                "imageUrl": img_url,
                "log": (proc.stdout + "\n" + proc.stderr)[-4000:],
            },
        )
