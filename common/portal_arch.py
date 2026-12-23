"""Converts the Portal UI architecture JSON to Neura and VectorCGRA YAML.

The local web UI backend (`web_ui/portal_backend.py`) and the cgra-flow-ui
runner (through `common/sverilog_gen.py`) both use these converters, so the
mapping and the generated RTL follow the same reading of the user's design.
"""

from __future__ import annotations

from typing import Any

from common.arch_yaml import FlowList
from common.constants import fuTypeList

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
    """Derives link_overrides (disabled links and same-CGRA diagonals) from Portal `PEConnections`, plus explicit `link_overrides`."""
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
        is_same_cgra_diag = (
            src[0] == dst[0]
            and src[1] == dst[1]
            and abs(src[2] - dst[2]) == 1
            and abs(src[3] - dst[3]) == 1
        )
        if not is_disabled and not is_same_cgra_diag:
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
    link_overrides = _extract_link_overrides(arch, single_cgra_only=False)
    if link_overrides:
        data["link_overrides"] = link_overrides
    return data
