"""Converts the Portal UI architecture JSON to Neura and VectorCGRA YAML.

The local web UI backend (`web_ui/portal_backend.py`) and the cgra-flow-ui
runner (through `common/sverilog_gen.py`) both use these converters, so the
mapping and the generated RTL follow the same reading of the user's design.
"""

from __future__ import annotations

from typing import Any

from common.arch_yaml import FlowList
from common.constants import fuTypeList
from common.tile_ports import MAX_TILE_PORTS, base_links, tile_port_errors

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
    and multi-hop links between non-adjacent tiles.
    """
    pe_lookup: dict[str, tuple[int, int, int, int]] = {}
    disabled_pes: set[str] = set()
    for cg in arch.get("CGRAs") or []:
        cx = int(cg.get("x", 0))
        cy = int(cg.get("y", 0))
        for pe in cg.get("PEs") or []:
            pid = pe.get("id")
            if pid:
                pe_lookup[str(pid)] = (cx, cy, int(pe.get("x", 0)), int(pe.get("y", 0)))
                if pe.get("disabled"):
                    disabled_pes.add(str(pid))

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
        # VectorCGRA keeps a disabled tile's base links but cannot add a link to
        # it, and Neura drops links to disabled tiles. So a diagonal or multi-hop link
        # that touches a disabled tile is left out: it is never built and takes
        # no port.
        if not is_disabled and (str(src_id) in disabled_pes or str(dst_id) in disabled_pes):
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


# Largest CGRA (in tiles), and largest CGRA grid, the port check accepts.
MAX_CGRA_TILES = 64 * 64


def _cgra_dims(
    arch: dict[str, Any], rows: int, cols: int, mc_rows: int = 1, mc_cols: int = 1
) -> dict[tuple[int, int], tuple[int, int]]:
    """Rows and columns of every CGRA in the mc_rows x mc_cols grid.

    CGRAs the UI does not list are built from the defaults, so they are
    checked with the default size too.
    """
    if mc_rows * mc_cols > MAX_CGRA_TILES:
        raise ValueError(f"The CGRA grid is {mc_cols}x{mc_rows}; it has at most {MAX_CGRA_TILES} CGRAs.")
    dims = {(cx, cy): (rows, cols) for cy in range(mc_rows) for cx in range(mc_cols)}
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
            # The check walks every tile, so a bogus size must not stall it.
            if r * c > MAX_CGRA_TILES:
                raise ValueError(
                    f"CGRA {cgra} is {c}x{r}; a CGRA has at most {MAX_CGRA_TILES} tiles.")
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
        rows, cols, intra_topo, link_overrides, _cgra_dims(arch, rows, cols, mc_rows, mc_cols), max_ports
    )
    if link_overrides:
        data["link_overrides"] = link_overrides
    return data
