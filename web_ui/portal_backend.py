"""Local offline Supabase-compatible DB, storage, and 5-stage job executor.

Powers the real CGRA-Flow Portal React/MUI frontend locally inside Docker or on
a Linux/Mac workstation without Supabase, Vercel, or user accounts.

Supported Portal job types:
  - `mapping`             : Neura compiler (`mlir-neura-opt`) + DFG JSON + instructions JSON
  - `verilog-generation`  : VectorCGRA PyMTL3 SystemVerilog translation
  - `run_tests`           : VectorCGRA pytest verification suite
  - `synthesis`           : CACTI SPM area/power + ORFS `make synth` (Yosys slang) + OpenSTA tile power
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
from common.tile_ports import MAX_TILE_PORTS, base_links, tile_port_errors
from common.constants import fuTypeList
from common.kernel_runner import (
    compare_against_golden,
    infer_kernel_spec,
    patch_neura_yaml,
    run_c_golden,
    run_vectorcgra_rtl_simulation,
    run_zeonica_simulation,
)
from common.neura_compiler import NeuraCompiler, NeuraCompilerError, NeuraToolchain
from common.tool_runners import (
    prepare_openroad_files,
    run_cacti_estimation,
    run_opensta_power_estimation,
)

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
    # Portal UI aliases (logic/shift/cmp/sel have their own independent switches)
    "alu": ["add"],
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


def _safe_id(raw: Any, fallback: str = "default") -> str:
    text = str(raw or "").strip()
    cleaned = re.sub(r"[^A-Za-z0-9._-]", "_", text)
    if not cleaned or cleaned in (".", "..") or ".." in cleaned:
        return fallback
    return cleaned


def _arch_data_bitwidth(arch_wrapper: dict[str, Any]) -> int:
    """Datapath width the UI architecture selects (16 when unset)."""
    arch = arch_wrapper.get("architecture", arch_wrapper) if isinstance(arch_wrapper, dict) else {}
    return int(arch.get("dataBitwidth", 16))


def _arch_max_ports(arch_wrapper: dict[str, Any]) -> int:
    """Per-tile port limit of the UI architecture (`maxPortsPerTile`, 8 when unset).

    It is exported as `max_ports_per_tile` so Neura and VectorCGRA check the
    same number. VectorCGRA tiles have at most MAX_TILE_PORTS ports.
    """
    arch = arch_wrapper.get("architecture", arch_wrapper) if isinstance(arch_wrapper, dict) else {}
    value = arch.get("maxPortsPerTile", MAX_TILE_PORTS)
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_TILE_PORTS:
        raise ValueError(
            f"maxPortsPerTile is {value!r}, but a tile supports 1 to {MAX_TILE_PORTS} ports"
        )
    return value


def _get_project_arch(proj: dict[str, Any]) -> dict[str, Any]:
    """Reads architecture JSON from `projects.data` (Portal canonical) with legacy fallback."""
    val = proj.get("data")
    if isinstance(val, dict) and val:
        return val
    legacy = proj.get("architecture")
    if isinstance(legacy, dict) and legacy:
        return legacy
    return {}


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
    return enabled


def _extract_link_overrides(arch: dict[str, Any], *, single_cgra_only: bool = False) -> list[dict[str, Any]]:
    """Derives link_overrides from Portal `PEConnections`, plus explicit `link_overrides`.

    Exports disabled links and every same-CGRA link that is not between
    horizontally or vertically adjacent tiles: diagonals, which a mesh lacks,
    and skip links between non-adjacent tiles.
    """
    pe_lookup: dict[str, tuple[int, int, int, int]] = {}
    for cg in arch.get("CGRAs") or []:
        cx = int(cg.get("x", 0))
        cy = int(cg.get("y", 0))
        for pe in cg.get("PEs") or []:
            pid = pe.get("id")
            if pid:
                pe_lookup[str(pid)] = (cx, cy, int(pe.get("x", 0)), int(pe.get("y", 0)))

    def link_key(ov: dict[str, Any]) -> tuple[Any, ...]:
        return tuple(
            ov.get(k)
            for k in (
                "src_cgra_x", "src_cgra_y", "src_tile_x", "src_tile_y",
                "dst_cgra_x", "dst_cgra_y", "dst_tile_x", "dst_tile_y",
            )
        )

    derived: dict[tuple[Any, ...], dict[str, Any]] = {}
    for conn in arch.get("PEConnections") or []:
        if not isinstance(conn, dict):
            continue
        is_disabled = conn.get("disabled") is True or conn.get("enabled") is False
        # The UI and MCP write `source`/`destination`; older payloads used `from`/`to`.
        src_id = (conn.get("source") or conn.get("from") or {}).get("peId")
        dst_id = (conn.get("destination") or conn.get("to") or {}).get("peId")
        src = pe_lookup.get(str(src_id)) if src_id else None
        dst = pe_lookup.get(str(dst_id)) if dst_id else None
        if not src or not dst:
            continue
        if single_cgra_only and not (src[0] == 0 and src[1] == 0 and dst[0] == 0 and dst[1] == 0):
            continue
        same_cgra = src[0] == dst[0] and src[1] == dst[1]
        dx, dy = dst[2] - src[2], dst[3] - src[3]
        is_cardinal_neighbor = abs(dx) + abs(dy) == 1
        if not is_disabled and not (same_cgra and not is_cardinal_neighbor):
            continue
        pairs = [(src, dst), (dst, src)] if conn.get("bidirectional") is True else [(src, dst)]
        for a, b in pairs:
            ov = {
                "src_cgra_x": a[0],
                "src_cgra_y": a[1],
                "dst_cgra_x": b[0],
                "dst_cgra_y": b[1],
                "src_tile_x": a[2],
                "src_tile_y": a[3],
                "dst_tile_x": b[2],
                "dst_tile_y": b[3],
                "existence": not is_disabled,
            }
            key = link_key(ov)
            # A disabled record for the same directed link wins over an enabled one.
            if key not in derived or is_disabled:
                derived[key] = ov

    # Explicit link_overrides take precedence over links derived from PEConnections.
    explicit = [dict(ov) for ov in arch.get("link_overrides") or [] if isinstance(ov, dict)]
    explicit_keys = {link_key(ov) for ov in explicit}
    overrides = [ov for key, ov in derived.items() if key not in explicit_keys] + explicit
    return overrides


def _cgra_dims(arch: dict[str, Any], rows: int, cols: int) -> dict[tuple[int, int], tuple[int, int]]:
    """Rows and columns of each CGRA, falling back to the defaults."""
    dims = {}
    for cg in arch.get("CGRAs") or []:
        cx, cy = int(cg.get("x", 0)), int(cg.get("y", 0))
        dims[(cx, cy)] = (int(cg.get("perCgraRows", rows)), int(cg.get("perCgraColumns", cols)))
    return dims


def _check_tile_ports(
    rows: int,
    cols: int,
    topology: str,
    link_overrides: list[dict[str, Any]],
    cgra_dims: dict[tuple[int, int], tuple[int, int]] | None = None,
    max_ports: int = MAX_TILE_PORTS,
) -> None:
    """Raises ValueError when a tile of any CGRA needs more than `max_ports` ports.

    Each CGRA is checked with its own size (`cgra_dims`, default rows x cols).
    Only links inside one CGRA count; links between CGRAs use the reserved
    edge-facing ports.
    """
    dims = dict(cgra_dims or {(0, 0): (rows, cols)})
    per_cgra: dict[tuple[int, int], set] = {}

    def links_of(cgra: tuple[int, int]) -> set:
        if cgra not in per_cgra:
            r, c = dims.setdefault(cgra, (rows, cols))
            per_cgra[cgra] = base_links(r, c, topology)
        return per_cgra[cgra]

    for cgra in dims:
        links_of(cgra)
    for ov in link_overrides:
        src_cgra = (int(ov.get("src_cgra_x", 0)), int(ov.get("src_cgra_y", 0)))
        dst_cgra = (int(ov.get("dst_cgra_x", 0)), int(ov.get("dst_cgra_y", 0)))
        if src_cgra != dst_cgra:
            continue
        links = links_of(src_cgra)
        link = ((int(ov["src_tile_x"]), int(ov["src_tile_y"])), (int(ov["dst_tile_x"]), int(ov["dst_tile_y"])))
        if ov.get("existence", True):
            links.add(link)
        else:
            links.discard(link)
    errors = []
    for cgra, links in sorted(per_cgra.items()):
        prefix = f"CGRA ({cgra[0]}, {cgra[1]}) " if len(per_cgra) > 1 else ""
        r, c = dims[cgra]
        errors += [prefix + e for e in tile_port_errors(r, c, links, max_ports)]
    if errors:
        raise ValueError("Too many links on a tile:\n" + "\n".join(errors))


def portal_arch_to_neura_yaml(arch_wrapper: dict[str, Any]) -> dict[str, Any]:
    """Converts Portal UI `architecture` JSON to Neura `architecture.yaml` dict."""
    arch = arch_wrapper.get("architecture", arch_wrapper) if isinstance(arch_wrapper, dict) else {}
    cgras = arch.get("CGRAs") or []
    first_cgra = cgras[0] if cgras else {}

    rows = int(first_cgra.get("perCgraRows", 4))
    cols = int(first_cgra.get("perCgraColumns", 4))
    ctrl_mem = max(int(first_cgra.get("configMemoryEntries", 16)), 1)
    max_ports = _arch_max_ports(arch)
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
            "max_ports_per_tile": max_ports,
            "base_topology": topo,
        },
        "tile_defaults": {
            "num_registers": 32,
            "fu_types": FlowList(list(fuTypeList)),
        },
        "link_defaults": {"latency": 1, "bandwidth": _arch_data_bitwidth(arch)},
    }

    # VectorCGRA CgraRTL connects DataMemControllerRTL only to left-column (tx == 0)
    # and bottom-row (ty == 0) tiles; strip LOAD/STORE ("mem", "mem_indexed") from
    # interior tiles (tx > 0 and ty > 0) so Neura never schedules memory ops onto
    # tiles whose SRAM ports are tied off in RTL.
    _sram_only_fus = {"mem", "mem_indexed"}
    tile_overrides: list[dict[str, Any]] = []
    seen_xy: set[tuple[int, int]] = set()
    for pe in first_cgra.get("PEs") or []:
        tx = int(pe.get("x", 0))
        ty = int(pe.get("y", 0))
        seen_xy.add((tx, ty))
        if pe.get("disabled"):
            tile_overrides.append(
                {"cgra_x": 0, "cgra_y": 0, "tile_x": tx, "tile_y": ty, "existence": False}
            )
        else:
            fus = (
                _extract_tile_fu_types(pe.get("tileFunctionalUnits"))
                if isinstance(pe.get("tileFunctionalUnits"), dict)
                else list(fuTypeList)
            )
            if tx > 0 and ty > 0:
                fus = [f for f in fus if f not in _sram_only_fus]
            if not fus:
                # Neura reads an empty fu_types override as "keep the defaults".
                raise ValueError(
                    f"Tile ({tx},{ty}) has no functional units left: interior tiles have no "
                    "SRAM port, so mem/mem_indexed are removed. Enable another FU or disable the tile."
                )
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
    for ty in range(1, rows):
        for tx in range(1, cols):
            if (tx, ty) not in seen_xy:
                fus = [f for f in fuTypeList if f not in _sram_only_fus]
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
    link_overrides = _extract_link_overrides(arch, single_cgra_only=True)
    _check_tile_ports(rows, cols, topo, link_overrides, max_ports=max_ports)
    if link_overrides:
        data["link_overrides"] = link_overrides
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
    max_ports = _arch_max_ports(arch)
    topo = str(arch.get("interTopology", "mesh")).lower()
    if topo not in ("mesh", "ring", "king_mesh"):
        topo = "mesh"
    intra_topo = str(first_cgra.get("intraTopology", arch.get("interTopology", "mesh"))).lower()
    intra_topo = "king_mesh" if intra_topo == "king_mesh" else "mesh"

    data: dict[str, Any] = {
        "architecture": {"name": str(arch.get("name", "NeuraMultiCgra")), "version": "1.0"},
        "multi_cgra_defaults": {
            "base_topology": topo,
            "rows": mc_rows,
            "columns": mc_cols,
            "memory": {
                "capacity": int(arch.get("totalSramKb", 256)),
                "data bitwidth": _arch_data_bitwidth(arch),
                "vector lanes": int(arch.get("vectorLanes", 1)),
            },
        },
        "cgra_defaults": {
            "rows": rows,
            "columns": cols,
            "configMemSize": cfg_mem,
            "per bank sram": sram_banks,
            # Intra-CGRA links: a mesh leaves out the diagonals.
            "base_topology": intra_topo,
            "max_ports_per_tile": max_ports,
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
    link_overrides = _extract_link_overrides(arch, single_cgra_only=False)
    _check_tile_ports(
        rows, cols, intra_topo, link_overrides, _cgra_dims(arch, rows, cols), max_ports
    )
    if link_overrides:
        data["link_overrides"] = link_overrides
    return data


def _default_portal_project() -> dict[str, Any]:
    """Creates the initial local project so `/` opens directly into the Workspace."""
    now = _iso_now()
    return {
        "id": "local-default",
        "user_id": "local-user",
        "name": "Local CGRA-Flow Project",
        "data": None,  # Workspace.jsx automatically populates defaultAppData when null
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
        self._synth_lock = threading.Lock()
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
        tmp_path = self.db_path.with_suffix(".json.tmp")
        tmp_path.write_text(json.dumps(target, indent=2), encoding="utf-8")
        os.replace(tmp_path, self.db_path)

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

        spawn_job_ids: list[str] = []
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
                raw_items = payload if isinstance(payload, list) else [payload if payload is not None else {}]
                prepared: list[dict[str, Any]] = []
                for raw_item in raw_items:
                    if not isinstance(raw_item, dict):
                        raise ValueError("Each inserted row must be a JSON object.")
                    item = dict(raw_item)
                    raw_id = item.get("id")
                    item["id"] = _safe_id(raw_id, str(uuid.uuid4())) if raw_id else str(uuid.uuid4())
                    item.setdefault("user_id", "local-user")
                    item.setdefault("created_at", now)
                    item.setdefault("updated_at", now)
                    if table == "jobs":
                        item.setdefault("status", "queued")
                        item.setdefault("info", {})
                        item.setdefault("error_message", None)
                    prepared.append(item)

                inserted: list[dict[str, Any]] = []
                for item in prepared:
                    rows.append(item)
                    inserted.append(dict(item))
                    if table == "jobs":
                        spawn_job_ids.append(item["id"])
                self._save_db_unlocked()
                if single or maybe_single:
                    res: Any = inserted[0] if inserted else None
                else:
                    res = inserted if isinstance(payload, list) else inserted[0]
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

        for jid in spawn_job_ids:
            threading.Thread(target=self._execute_job, args=(jid,), daemon=True).start()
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
                    # Reject stale non-terminal updates once a job has reached a terminal state.
                    if j.get("status") in ("success", "failed", "cancelled") and status in ("queued", "running"):
                        return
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
            elif jtype == "simulate":
                self._run_simulate(job, proj)
            elif jtype == "verify_kernel_rtl":
                self._run_verify_kernel_rtl(job, proj)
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
        job_id = _safe_id(job["id"], "job")
        t_start = time.time()
        jinfo = job.get("info") or {}
        raw_benches = jinfo.get("benchmarks") or ["fir"]
        bench_list = list(raw_benches.keys()) if isinstance(raw_benches, dict) else list(raw_benches)
        custom_kernel = jinfo.get("custom_kernel") if isinstance(jinfo.get("custom_kernel"), dict) else None

        job_dir = self.work_root / "jobs" / job_id
        job_dir.mkdir(parents=True, exist_ok=True)
        arch_dict = portal_arch_to_neura_yaml(_get_project_arch(proj))
        arch_yaml_path = job_dir / "architecture.yaml"
        dump_yaml(arch_dict, arch_yaml_path)

        compiler = NeuraCompiler(NeuraToolchain.discover(repo_root=self.repo_root))
        dot_bin = shutil.which("dot")
        results_by_bench: dict[str, Any] = {}
        ok_count = 0
        fail_count = 0

        for bench in bench_list:
            bt0 = time.time()
            safe_bench = _safe_id(bench, "bench")
            bdir = job_dir / "benchmarks" / safe_bench
            bdir.mkdir(parents=True, exist_ok=True)
            try:
                source_file_path: Optional[Path] = None
                if custom_kernel and (bench == custom_kernel.get("name") or len(bench_list) == 1):
                    mlir_path, kernel_name = self._prepare_custom_kernel(custom_kernel, bdir, compiler)
                    cand = bdir / Path(str(custom_kernel.get("filename") or "custom.cpp")).name
                    if cand.is_file():
                        source_file_path = cand
                else:
                    src = self._find_benchmark_source(bench)
                    snap = bdir / src.name
                    try:
                        shutil.copy2(src, snap)
                        source_file_path = snap
                    except OSError:
                        source_file_path = src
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
                    "kernel_name": kernel_name,
                    "source_path": str(source_file_path) if source_file_path else None,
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

    def _project_verilog_dir(self, project_id: Any) -> Path:
        return self.work_root / "verilog" / _safe_id(project_id, "local-default")

    def _run_verilog_generation(self, job: dict[str, Any], proj: dict[str, Any]) -> None:
        job_id = _safe_id(job["id"], "job")
        verilog_dir = self._project_verilog_dir(proj.get("id"))
        if verilog_dir.exists():
            shutil.rmtree(verilog_dir)
        verilog_dir.mkdir(parents=True, exist_ok=True)

        arch_dict = portal_arch_to_vector_cgra_yaml(_get_project_arch(proj))
        arch_path = verilog_dir / "arch.yaml"
        dump_yaml(arch_dict, arch_path)

        mc_def = arch_dict.get("multi_cgra_defaults") or {}
        data_nbits = int((mc_def.get("memory") or {}).get("data bitwidth", 16))
        if data_nbits not in (8, 16, 32):
            raise ValueError(
                f"Unsupported dataBitwidth = {data_nbits}. Supported values are 8, 16, or 32."
            )
        mc_rows = int(mc_def.get("rows", 1))
        mc_cols = int(mc_def.get("columns", 1))
        num_cgras = mc_rows * mc_cols
        if mc_rows > mc_cols:
            raise ValueError(
                f"VectorCGRA requires Multi-CGRA rows <= columns (got {mc_rows}x{mc_cols}). "
                f"Please use {mc_cols}x{mc_rows} instead."
            )

        helper = f"""
import os, sys
sys.path.insert(0, {str(self.repo_root)!r})
from pymtl3 import mk_bits, clog2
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
from VectorCGRA.multi_cgra.arch_parser.ArchParser import ArchParser as _SingleArchParser
_single_cgra_param = _SingleArchParser({str(arch_path)!r}).get_simplest_cgra_param()
try:
    CgraTemplateRTL_test.test_cgra_universal(opts, {str(arch_path)!r}, _single_cgra_param, data_nbits={data_nbits})
except TypeError:
    MeshMultiCgraTemplateRTL_test.test_simplified_multi_cgra(opts, {str(arch_path)!r})

# 2) For any Multi-CGRA (>= 2 CGRAs, including 1x2, 2x1, 2x2, hetero) and any configMemSize,
#    translate MeshMultiCgraTemplateRTL directly without hardcoded 2x2 test packets or fixed 4-bit CtrlAddrType.
if {num_cgras} >= 2:
    from VectorCGRA.multi_cgra.arch_parser.ArchParser import ArchParser
    from VectorCGRA.multi_cgra.MeshMultiCgraTemplateRTL import MeshMultiCgraTemplateRTL
    from VectorCGRA.fu.flexible.FlexibleFuRTL import FlexibleFuRTL
    from VectorCGRA.fu.single.AdderRTL import AdderRTL
    from VectorCGRA.fu.single.MulRTL import MulRTL
    from VectorCGRA.fu.single.LogicRTL import LogicRTL
    from VectorCGRA.fu.single.ShifterRTL import ShifterRTL
    from VectorCGRA.fu.single.PhiRTL import PhiRTL
    from VectorCGRA.fu.single.CompRTL import CompRTL
    from VectorCGRA.fu.single.GrantRTL import GrantRTL
    from VectorCGRA.fu.single.MemUnitRTL import MemUnitRTL
    from VectorCGRA.fu.single.SelRTL import SelRTL
    from VectorCGRA.fu.single.RetRTL import RetRTL
    from VectorCGRA.fu.float.FpAddRTL import FpAddRTL
    from VectorCGRA.fu.float.FpMulRTL import FpMulRTL
    from VectorCGRA.fu.triple.ThreeMulAdderShifterRTL import ThreeMulAdderShifterRTL
    from VectorCGRA.fu.double.SeqMulAdderRTL import SeqMulAdderRTL
    from VectorCGRA.fu.vector.VectorMulComboRTL import VectorMulComboRTL
    from VectorCGRA.fu.vector.VectorAdderComboRTL import VectorAdderComboRTL
    from VectorCGRA.lib.messages import mk_data, mk_ctrl, mk_cgra_payload, mk_intra_cgra_pkt

    arch_parser = ArchParser({str(arch_path)!r})
    mc = arch_parser.parse_multi_cgra_param()
    cgras_flat = [c for row in mc.cgras for c in row]
    n_cgras = mc.rows * mc.cols
    largest = max(cgras_flat, key=lambda c: c.rows * c.columns)
    num_tiles = largest.rows * largest.columns
    ctrl_mem_size = max(max(int(c.configMemSize) for c in cgras_flat), 2)
    num_banks_per_cgra = 2
    data_mem_size_per_bank = 32
    data_mem_size_global = data_mem_size_per_bank * num_banks_per_cgra * n_cgras
    per_cgra_data_size = data_mem_size_global // n_cgras
    controller2addr_map = {{i: [i * per_cgra_data_size, (i + 1) * per_cgra_data_size - 1] for i in range(n_cgras)}}

    DataType = mk_data({data_nbits}, 1)
    DataAddrType = mk_bits(clog2(data_mem_size_global))
    CtrlType = mk_ctrl(4, 2, 8, 8, 16)
    CtrlAddrType = mk_bits(clog2(ctrl_mem_size))
    CgraPayloadType = mk_cgra_payload(DataType, DataAddrType, CtrlType, CtrlAddrType)
    IntraCgraPktType = mk_intra_cgra_pkt(mc.cols, mc.rows, num_tiles, CgraPayloadType)
    FuList = [AdderRTL, MulRTL, LogicRTL, ShifterRTL, PhiRTL, CompRTL, GrantRTL, MemUnitRTL, SelRTL, RetRTL, FpAddRTL, FpMulRTL, SeqMulAdderRTL, VectorMulComboRTL, VectorAdderComboRTL]

    id2validTiles = {{i: c.getValidTiles() for i, c in enumerate(cgras_flat)}}
    id2validLinks = {{i: c.getValidLinks() for i, c in enumerate(cgras_flat)}}
    id2dataSPM = {{i: c.dataSPM for i, c in enumerate(cgras_flat)}}
    id2ctrlMemSize_map = {{i: c.configMemSize for i, c in enumerate(cgras_flat)}}
    id2cgraSize_map = {{i: [c.rows, c.columns] for i, c in enumerate(cgras_flat)}}

    th = MeshMultiCgraTemplateRTL_test.TestHarness(
        MeshMultiCgraTemplateRTL, FlexibleFuRTL, FuList, IntraCgraPktType,
        mc.rows, mc.cols, ctrl_mem_size, data_mem_size_global,
        data_mem_size_per_bank, num_banks_per_cgra, 16,
        [], [], 1, 1,
        id2ctrlMemSize_map, id2cgraSize_map,
        id2validTiles, id2validLinks, id2dataSPM,
        True, controller2addr_map, [], lambda a, b: True,
    )
    th.elaborate()
    _translate_only_config(th, opts, duts=['dut'])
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
            ("test/test_cgra_param.py", "CGRA Param Unit Tests", [pytest_bin, "test/test_cgra_param.py", "-v", "--tb=short"]),
            ("test/test_arch_yaml.py", "Arch YAML Bridge Tests", [pytest_bin, "test/test_arch_yaml.py", "-v", "--tb=short"]),
            ("test/test_neura_compiler.py", "Neura Compiler Tests", [pytest_bin, "test/test_neura_compiler.py", "-v", "--tb=short"]),
            ("VectorCGRA/multi_cgra/test/MeshMultiCgraTemplateRTL_test.py", "VectorCGRA Multi-CGRA RTL", [pytest_bin, "VectorCGRA/multi_cgra/test/MeshMultiCgraTemplateRTL_test.py", "-k", "test_simplified_multi_cgra or test_1d_heterogeneous_multi_cgra_1x2", "-v", "--tb=short"]),
        ]
        cases = [
            {"file": test_file, "label": label, "name": label, "status": "pending", "durationMs": None, "output": ""}
            for test_file, label, _ in test_targets
        ]
        self._update_job(job_id, status="running", info={"cases": cases, "total": len(cases), "completed": 0})

        completed = 0
        any_failed = False
        for idx, (_test_file, _label, cmd) in enumerate(test_targets):
            cases[idx]["status"] = "running"
            self._update_job(job_id, status="running", info={"cases": list(cases), "total": len(cases), "completed": completed})
            t_case = time.time()
            proc = subprocess.run(cmd, cwd=str(self.repo_root), capture_output=True, text=True, check=False)
            passed = proc.returncode == 0
            cases[idx]["status"] = "pass" if passed else "fail"
            cases[idx]["durationMs"] = int(round((time.time() - t_case) * 1000))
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

    @staticmethod
    def _default_sram_tech_nm(platform: str) -> int:
        return {"nangate45": 45, "asap7": 22, "sky130hd": 90}.get(platform, 45)

    @staticmethod
    def _platform_liberty_files(orfs_flow: Path, platform: str) -> list[Path]:
        lib_dir = orfs_flow / "platforms" / platform / "lib"
        if platform == "nangate45":
            typical = lib_dir / "NangateOpenCellLibrary_typical.lib"
            return [typical] if typical.is_file() else []
        if platform == "asap7":
            nldm = lib_dir / "NLDM"
            if nldm.is_dir():
                return sorted(p for p in nldm.glob("*_RVT_TT_nldm_*.lib") if p.is_file())
        if lib_dir.is_dir():
            return sorted(p for p in lib_dir.glob("*.lib") if p.is_file())
        return []

    def _run_synthesis(self, job: dict[str, Any], proj: dict[str, Any]) -> None:
        job_id = job["id"]
        t0 = time.time()
        jinfo = job.get("info") or {}
        platform = _safe_id(jinfo.get("platform") or "nangate45", "nangate45")
        raw_sram_nm = jinfo.get("sramTechNm")
        try:
            sram_tech_nm = int(raw_sram_nm) if raw_sram_nm is not None else self._default_sram_tech_nm(platform)
        except (TypeError, ValueError):
            sram_tech_nm = self._default_sram_tech_nm(platform)

        arch_wrapper = _get_project_arch(proj)
        arch = arch_wrapper.get("architecture", arch_wrapper) if isinstance(arch_wrapper, dict) else {}
        cgras = arch.get("CGRAs") or [{}]
        first = cgras[0]
        spm_kb = max(int(first.get("sramBanks", 4)), 1)
        rows = max(int(first.get("perCgraRows", 4)), 1)

        verilog_dir = self._project_verilog_dir(proj.get("id"))
        design_v = verilog_dir / "design.v"
        if not design_v.is_file():
            raise FileNotFoundError(
                "No generated SVerilog found for this project. Run 'Generate SVerilog' first."
            )

        self._update_job(
            job_id,
            status="running",
            info={"progress": 15, "stage": "cacti", "platform": platform, "sramTechNm": sram_tech_nm},
        )
        cacti = run_cacti_estimation(
            self.repo_root,
            spm_size_kb=spm_kb,
            read_ports=rows,
            write_ports=rows,
            tech_um=sram_tech_nm / 1000.0,
        )
        spm_power = round(cacti.spm_power_mw, 4) if cacti else None
        spm_area = round(cacti.spm_area_mm2, 6) if cacti else None

        orfs_flow = self.repo_root / "tools" / "OpenROAD-flow-scripts" / "flow"
        if not (orfs_flow / "Makefile").is_file():
            raise FileNotFoundError(
                f"OpenROAD-flow-scripts Makefile not found at {orfs_flow / 'Makefile'}. "
                "Install OpenROAD-flow-scripts under tools/OpenROAD-flow-scripts or run inside "
                "ghcr.io/tancheng/cgra-flow:local-web-ui."
            )
        sdc_path = self.repo_root / "docker" / "constraint.sdc"
        mk_path = self.repo_root / "docker" / "config.mk"
        mk_text = mk_path.read_text(encoding="utf-8", errors="replace")
        uses_slang = bool(
            re.search(r"^\s*(?:export\s+)?SYNTH_HDL_FRONTEND\s*[:?]?=\s*slang\b", mk_text, re.MULTILINE)
        )
        num_cores = os.environ.get("NUM_CORES", "4")

        with self._synth_lock:
            self._update_job(
                job_id,
                status="running",
                info={
                    "progress": 35,
                    "stage": "prepare_orfs",
                    "platform": platform,
                    "sramTechNm": sram_tech_nm,
                    "timeCost": round(time.time() - t0, 1),
                },
            )
            cfg_path = prepare_openroad_files(
                self.repo_root,
                platform_name=platform,
                constraint_file=sdc_path,
                config_file=mk_path,
                module_name="CgraTemplateRTL",
                verilog_dir=verilog_dir,
                orfs_flow_dir=orfs_flow,
                run_sv2v=not uses_slang,
            )
            rel_cfg = os.path.relpath(cfg_path, orfs_flow)

            self._update_job(
                job_id,
                status="running",
                info={
                    "progress": 55,
                    "stage": "yosys_synth",
                    "platform": platform,
                    "sramTechNm": sram_tech_nm,
                    "timeCost": round(time.time() - t0, 1),
                },
            )
            sp = subprocess.run(
                ["make", f"DESIGN_CONFIG=./{rel_cfg}", f"NUM_CORES={num_cores}", "synth"],
                cwd=str(orfs_flow),
                env=dict(os.environ),
                capture_output=True,
                text=True,
                check=False,
            )
            if sp.returncode != 0:
                raise RuntimeError(
                    f"ORFS Yosys synthesis failed (rc={sp.returncode}): {(sp.stderr or sp.stdout)[-1500:]}"
                )

            tile_area: Optional[float] = None
            stats = orfs_flow / "reports" / platform / "CgraTemplateRTL" / "base" / "synth_stat.txt"
            if stats.is_file():
                for line in stats.read_text(encoding="utf-8", errors="replace").splitlines():
                    if "Chip area for module " in line:
                        try:
                            tile_area = round(float(line.split(": ")[1]) / 1_000_000.0, 4)
                        except (IndexError, ValueError):
                            pass
                        break
            if tile_area is None:
                raise RuntimeError("ORFS Yosys synthesis completed but tile area could not be parsed from synth_stat.txt.")

            self._update_job(
                job_id,
                status="running",
                info={
                    "progress": 85,
                    "stage": "opensta_power",
                    "platform": platform,
                    "sramTechNm": sram_tech_nm,
                    "timeCost": round(time.time() - t0, 1),
                },
            )
            synth_results_dir = orfs_flow / "results" / platform / "CgraTemplateRTL" / "base"
            synth_netlist = synth_results_dir / "1_2_yosys.v"
            if not synth_netlist.is_file():
                synth_netlist = synth_results_dir / "1_synth.v"
            liberties = self._platform_liberty_files(orfs_flow, platform)
            tile_power = run_opensta_power_estimation(
                synth_netlist,
                liberties,
                design_name="CgraTemplateRTL",
                clock_period_ns=2.0,
                toggle_activity=0.2,
                work_dir=synth_netlist.parent,
            )

        self._update_job(
            job_id,
            status="success",
            info={
                "progress": 100,
                "stage": "done",
                "platform": platform,
                "sramTechNm": sram_tech_nm,
                "timeCost": round(time.time() - t0, 1),
                "tileArea": tile_area,
                "tilePower": tile_power,
                "spmArea": spm_area,
                "spmPower": spm_power,
            },
        )

    def _run_layout(self, job: dict[str, Any]) -> None:
        job_id = _safe_id(job["id"], "job")
        t0 = time.time()
        jinfo = job.get("info") or {}
        platform = _safe_id(jinfo.get("platform") or "nangate45", "nangate45")
        verilog_dir = self._project_verilog_dir(job.get("project_id"))
        if not (verilog_dir / "design.v").is_file():
            raise FileNotFoundError(
                "No generated SVerilog found for this project. Run 'Generate SVerilog' first."
            )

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
        mk_text = mk_path.read_text(encoding="utf-8", errors="replace")
        uses_slang = bool(
            re.search(r"^\s*(?:export\s+)?SYNTH_HDL_FRONTEND\s*[:?]?=\s*slang\b", mk_text, re.MULTILINE)
        )
        num_cores = os.environ.get("NUM_CORES", "4")
        orfs_env = {
            **os.environ,
            "QT_QPA_PLATFORM": os.environ.get("QT_QPA_PLATFORM", "offscreen"),
            "NUM_CORES": num_cores,
        }
        logs_dir = orfs_flow / "logs" / platform / "CgraTemplateRTL" / "base"
        stage_progress = (
            ("6_report", 95),
            ("6_1_merge", 93),
            ("5_3_fillcell", 90),
            ("5_2_route", 84),
            ("5_1_grt", 76),
            ("4_1_cts", 68),
            ("3_5_place_dp", 64),
            ("3_4_place_resized", 60),
            ("3_3_place_gp", 56),
            ("2_1_floorplan", 50),
            ("1_2_yosys", 45),
            ("1_1_yosys_canonicalize", 42),
        )

        with self._synth_lock:
            cfg_path = prepare_openroad_files(
                self.repo_root,
                platform_name=platform,
                constraint_file=sdc_path,
                config_file=mk_path,
                module_name="CgraTemplateRTL",
                verilog_dir=verilog_dir,
                orfs_flow_dir=orfs_flow,
                run_sv2v=not uses_slang,
            )
            rel_cfg = os.path.relpath(cfg_path, orfs_flow)
            self._update_job(job_id, status="running", info={"progress": 40, "stage": "openroad_pnr"})
            run_t0 = time.time()
            stop_watch = threading.Event()

            def _watch_orfs_stage() -> None:
                last_stage = "openroad_pnr"
                while not stop_watch.wait(5.0):
                    if not logs_dir.is_dir():
                        continue
                    for prefix, pct in stage_progress:
                        matched = False
                        for suffix in (".tmp.log", ".log"):
                            cand = logs_dir / f"{prefix}{suffix}"
                            try:
                                if cand.is_file() and cand.stat().st_mtime >= run_t0:
                                    matched = True
                                    break
                            except OSError:
                                pass
                        if matched:
                            if prefix != last_stage:
                                last_stage = prefix
                                self._update_job(
                                    job_id,
                                    status="running",
                                    info={"progress": pct, "stage": prefix},
                                )
                            break

            watcher = threading.Thread(target=_watch_orfs_stage, daemon=True)
            watcher.start()
            try:
                proc = subprocess.run(
                    ["make", f"DESIGN_CONFIG=./{rel_cfg}", f"NUM_CORES={num_cores}"],
                    cwd=str(orfs_flow),
                    env=orfs_env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
            finally:
                stop_watch.set()
                watcher.join()
            if proc.returncode != 0:
                raise RuntimeError((proc.stderr or proc.stdout)[-2000:] or "OpenROAD layout failed")

            reports_dir = orfs_flow / "reports" / platform / "CgraTemplateRTL" / "base"
            layout_views = (
                ("all", "final_all.webp"),
                ("routing", "final_routing.webp"),
                ("congestion", "final_congestion.webp"),
                ("clocks", "final_clocks.webp"),
                ("placement", "final_placement.webp"),
                ("ir_drop", "final_ir_drop.webp"),
            )
            images: dict[str, str] = {}
            for view_key, filename in layout_views:
                img_path = reports_dir / filename
                if img_path.is_file():
                    images[view_key] = self._store_artifact(
                        "layout-images", f"{job_id}/{filename}", img_path.read_bytes()
                    )
            img_url = images.get("all") or next(iter(images.values()), None)

        self._update_job(
            job_id,
            status="success",
            info={
                "progress": 100,
                "stage": "done",
                "timeCost": round(time.time() - t0, 1),
                "imageUrl": img_url,
                "images": images,
                "log": (proc.stdout + "\n" + proc.stderr)[-4000:],
            },
        )

    def _resolve_mapped_kernel(
        self,
        job: dict[str, Any],
        proj: dict[str, Any],
    ) -> tuple[str, str, Path, Path, Optional[Path], Path]:
        """Resolves (mapping_job_id, benchmark, source_path, yaml_path, llvm_ir_path, kernel_name)."""
        jinfo = job.get("info") or {}
        req_mapping_id = jinfo.get("mapping_job_id")
        req_bench = jinfo.get("benchmark")
        proj_id = proj.get("id")

        with self._lock:
            mapping_jobs = [
                dict(j)
                for j in self._db["jobs"]
                if j.get("type") == "mapping"
                and j.get("status") == "success"
                and (proj_id is None or j.get("project_id") == proj_id)
            ]
        mapping_jobs.sort(key=lambda j: str(j.get("created_at") or ""), reverse=True)

        chosen_job = None
        if req_mapping_id:
            chosen_job = next((j for j in mapping_jobs if j.get("id") == req_mapping_id), None)
            if chosen_job is None:
                raise ValueError(f"Requested mapping job '{req_mapping_id}' was not found or did not succeed.")
        elif mapping_jobs:
            chosen_job = mapping_jobs[0]
        if chosen_job is None:
            raise ValueError("No completed mapping job found for this project. Run Mapping first.")

        map_id = _safe_id(chosen_job["id"], "job")
        benches = (chosen_job.get("info") or {}).get("benchmarks") or {}
        if req_bench:
            if req_bench not in benches or benches[req_bench].get("status") != "success":
                raise ValueError(f"Requested benchmark '{req_bench}' did not succeed in mapping job '{map_id}'.")
            bench_name = req_bench
        else:
            bench_name = next((k for k, v in benches.items() if v.get("status") == "success"), None)
        if not bench_name:
            raise ValueError("Selected mapping job has no successful benchmark.")

        bench_meta = benches[bench_name]
        safe_bench = _safe_id(bench_name, "bench")
        bdir = self.work_root / "jobs" / map_id / "benchmarks" / safe_bench
        yaml_path = bdir / "tmp-generated-instructions.yaml"
        if not yaml_path.is_file():
            raise FileNotFoundError(f"Compiled instructions YAML not found: {yaml_path}")

        llvm_ir_path = None
        for ir_name in ("kernel-full.ll", "kernel-only.ll"):
            cand_ir = bdir / ir_name
            if cand_ir.is_file():
                llvm_ir_path = cand_ir
                break
        if llvm_ir_path is None:
            raise FileNotFoundError(f"LLVM IR (kernel-full.ll) not found in {bdir}; cannot infer kernel signature.")

        src_str = bench_meta.get("source_path")
        src_path = Path(src_str) if src_str and Path(src_str).is_file() else None
        if src_path is None:
            # Fallback: look for uploaded .c/.cpp inside bdir (case-insensitive)
            for cand in sorted(bdir.iterdir()):
                if cand.is_file() and cand.suffix.lower() in {".cpp", ".c", ".cc", ".cxx"}:
                    src_path = cand
                    break
        if src_path is None:
            try:
                src_path = self._find_benchmark_source(bench_name)
            except FileNotFoundError:
                if any(
                    c.is_file()
                    and c.suffix.lower() == ".mlir"
                    and c.name not in ("kernel.mlir", "kernel-mapping.mlir")
                    for c in bdir.iterdir()
                ):
                    raise ValueError(
                        f"Benchmark '{bench_name}' was uploaded as MLIR without C/C++ source; "
                        "Golden-compared simulation and RTL verification require C/C++ source."
                    )
                raise
        elif src_path.suffix.lower() == ".mlir":
            raise ValueError(
                f"Benchmark '{bench_name}' is MLIR-only ({src_path.name}); "
                "Golden-compared simulation and RTL verification require C/C++ source."
            )

        kernel_name = str(bench_meta.get("kernel_name") or bench_name)
        return map_id, bench_name, src_path, yaml_path, llvm_ir_path, kernel_name

    def _run_simulate(self, job: dict[str, Any], proj: dict[str, Any]) -> None:
        """Runs Zeonica cycle-accurate simulation vs C Golden with trace export."""
        job_id = _safe_id(job["id"], "job")
        jinfo = job.get("info") or {}
        t0 = time.time()

        map_id, bench_name, src_path, yaml_path, llvm_ir_path, kernel_name = (
            self._resolve_mapped_kernel(job, proj)
        )
        work_dir = self.work_root / "jobs" / job_id / "simulate"
        work_dir.mkdir(parents=True, exist_ok=True)

        user_inputs = jinfo.get("inputs") if isinstance(jinfo.get("inputs"), dict) else None
        spec = infer_kernel_spec(src_path, llvm_ir_path, kernel_name, user_inputs=user_inputs)
        patched_yaml = work_dir / "patched_instructions.yaml"
        patch_meta = patch_neura_yaml(spec, yaml_path, patched_yaml)

        self._update_job(job_id, status="running", info={"stage": "golden", "benchmark": bench_name})
        golden = run_c_golden(src_path, spec, work_dir / "golden")

        self._update_job(job_id, status="running", info={"stage": "zeonica", "benchmark": bench_name})
        enable_trace = bool(jinfo.get("enable_trace", True))
        sim_res, trace_path = run_zeonica_simulation(
            patched_yaml=patched_yaml,
            spec=spec,
            rows=patch_meta["rows"],
            columns=patch_meta["columns"],
            work_dir=work_dir / "zeonica",
            repo_root=self.repo_root,
            build_dir=self.work_root,
            enable_trace=enable_trace,
        )
        comparison = compare_against_golden(spec, golden, sim_res)

        trace_url = None
        if trace_path and trace_path.is_file():
            trace_url = self._store_artifact(
                "job-artifacts",
                f"{job_id}/zeonica_trace.json",
                trace_path.read_bytes(),
            )

        info = {
            "simulator": "zeonica",
            "mapping_job_id": map_id,
            "benchmark": bench_name,
            "kernel_name": spec.kernel_name,
            "compiled_ii": patch_meta["compiled_ii"],
            "rows": patch_meta["rows"],
            "columns": patch_meta["columns"],
            "passed": comparison["passed"],
            "cycles": comparison["cycles"],
            "wall_seconds": round(time.time() - t0, 3),
            "sim_wall_seconds": sim_res.get("wall_seconds"),
            "spec": spec.to_summary_dict(),
            "comparison": comparison,
            "traceUrl": trace_url,
        }
        self._update_job(job_id, status="success", info=info)

    def _run_verify_kernel_rtl(self, job: dict[str, Any], proj: dict[str, Any]) -> None:
        """Runs one or more mapped kernels on VectorCGRA CgraRTL and compares against C Golden."""
        job_id = _safe_id(job["id"], "job")
        jinfo = job.get("info") or {}
        t0 = time.time()
        # Simulate the datapath width the generated hardware uses.
        data_bitwidth = _arch_data_bitwidth(_get_project_arch(proj))

        # Pin a single mapping job for the entire batch so concurrent mappings cannot split it.
        req_mapping_id = jinfo.get("mapping_job_id")
        proj_id = proj.get("id")
        with self._lock:
            mapping_jobs = [
                dict(j)
                for j in self._db["jobs"]
                if j.get("type") == "mapping"
                and j.get("status") == "success"
                and (proj_id is None or j.get("project_id") == proj_id)
            ]
        mapping_jobs.sort(key=lambda j: str(j.get("created_at") or ""), reverse=True)
        chosen_job = (
            next((j for j in mapping_jobs if j.get("id") == req_mapping_id), None)
            if req_mapping_id
            else (mapping_jobs[0] if mapping_jobs else None)
        )
        if not chosen_job:
            raise ValueError("No completed mapping job found for this project. Run Mapping first.")
        pinned_mapping_id = chosen_job["id"]

        req_benches = jinfo.get("benchmarks")
        if isinstance(req_benches, list) and req_benches:
            bench_list = [str(b) for b in req_benches if b]
        elif jinfo.get("benchmark"):
            bench_list = [str(jinfo["benchmark"])]
        else:
            benches_map = (chosen_job.get("info") or {}).get("benchmarks") or {}
            bench_list = [k for k, v in benches_map.items() if v.get("status") == "success"]
            if not bench_list:
                raise ValueError("Selected mapping job has no successful benchmarks.")

        user_inputs = jinfo.get("inputs") if isinstance(jinfo.get("inputs"), dict) else None
        max_cycles = int(jinfo.get("max_cycles") or 1200)

        cases: list[dict[str, Any]] = [
            {"benchmark": b, "status": "pending"} for b in bench_list
        ]
        completed = 0
        passed_count = 0
        failed_count = 0
        last_map_id = None
        first_result: Optional[dict[str, Any]] = None

        for idx, bname in enumerate(bench_list):
            bt0 = time.time()
            cases[idx] = {"benchmark": bname, "status": "running", "stage": "golden"}
            self._update_job(
                job_id,
                status="running",
                info={
                    "stage": "golden",
                    "benchmark": bname,
                    "total": len(bench_list),
                    "completed": completed,
                    "cases": list(cases),
                },
            )
            try:
                per_job = dict(job)
                per_job["info"] = {**jinfo, "mapping_job_id": pinned_mapping_id, "benchmark": bname}
                map_id, resolved_bench, src_path, yaml_path, llvm_ir_path, kernel_name = (
                    self._resolve_mapped_kernel(per_job, proj)
                )
                last_map_id = map_id

                safe_b = _safe_id(resolved_bench, "bench")
                work_dir = self.work_root / "jobs" / job_id / "verify_kernel_rtl" / safe_b
                work_dir.mkdir(parents=True, exist_ok=True)

                spec = infer_kernel_spec(src_path, llvm_ir_path, kernel_name, user_inputs=user_inputs)
                patched_yaml = work_dir / "patched_instructions.yaml"
                patch_meta = patch_neura_yaml(spec, yaml_path, patched_yaml)

                golden = run_c_golden(src_path, spec, work_dir / "golden")

                cases[idx] = {"benchmark": resolved_bench, "status": "running", "stage": "vectorcgra_rtl"}
                self._update_job(
                    job_id,
                    status="running",
                    info={
                        "stage": "vectorcgra_rtl",
                        "benchmark": resolved_bench,
                        "total": len(bench_list),
                        "completed": completed,
                        "cases": list(cases),
                    },
                )

                rtl_res = run_vectorcgra_rtl_simulation(
                    patched_yaml=patched_yaml,
                    spec=spec,
                    work_dir=work_dir / "vcgra",
                    repo_root=self.repo_root,
                    max_cycles=max_cycles,
                    backend=str(jinfo.get("backend") or "auto"),
                    cache_dir=self.work_root / "verilator_cache",
                    arch_yaml=self.work_root / "jobs" / map_id / "architecture.yaml",
                    data_bitwidth=data_bitwidth,
                )
                comparison = compare_against_golden(
                    spec, golden, rtl_res, data_bitwidth=data_bitwidth)
                ok = bool(comparison["passed"])
                if ok:
                    passed_count += 1
                else:
                    failed_count += 1

                case_entry = {
                    "benchmark": resolved_bench,
                    "kernel_name": spec.kernel_name,
                    "backend": rtl_res.get("backend", "sim"),
                    "fallback_reason": rtl_res.get("fallback_reason"),
                    "status": "pass" if ok else "fail",
                    "passed": ok,
                    "compiled_ii": patch_meta["compiled_ii"],
                    "rows": patch_meta["rows"],
                    "columns": patch_meta["columns"],
                    "cycles": comparison["cycles"],
                    "total_cycles": rtl_res.get("total_cycles"),
                    "wall_seconds": round(time.time() - bt0, 2),
                    "comparison": comparison,
                    "spec": spec.to_summary_dict(),
                }
                cases[idx] = case_entry
                if first_result is None:
                    first_result = case_entry
            except Exception as exc:
                failed_count += 1
                cases[idx] = {
                    "benchmark": bname,
                    "status": "fail",
                    "passed": False,
                    "wall_seconds": round(time.time() - bt0, 2),
                    "error": str(exc),
                }
            completed += 1
            self._update_job(
                job_id,
                status="running",
                info={
                    "stage": "vectorcgra_rtl",
                    "benchmark": bname,
                    "total": len(bench_list),
                    "completed": completed,
                    "cases": list(cases),
                },
            )

        all_passed = failed_count == 0 and passed_count > 0
        info: dict[str, Any] = {
            "simulator": "vectorcgra_rtl",
            "mapping_job_id": last_map_id,
            "total": len(bench_list),
            "completed": completed,
            "passed_count": passed_count,
            "failed_count": failed_count,
            "passed": all_passed,
            "wall_seconds": round(time.time() - t0, 2),
            "cases": cases,
        }
        # Preserve top-level single-kernel fields for backward compatibility
        if first_result:
            info.update({
                "benchmark": first_result["benchmark"],
                "kernel_name": first_result["kernel_name"],
                "compiled_ii": first_result["compiled_ii"],
                "rows": first_result["rows"],
                "columns": first_result["columns"],
                "cycles": first_result["cycles"],
                "total_cycles": first_result.get("total_cycles"),
                "spec": first_result.get("spec"),
                "comparison": first_result.get("comparison"),
            })
        self._update_job(job_id, status="success", info=info)
