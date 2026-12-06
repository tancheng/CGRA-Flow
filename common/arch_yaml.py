"""Architecture YAML generation and conversion utilities for VectorCGRA and Neura (dataflow).

CGRA-Flow drives two downstream tools that use closely related YAML schemas:
  - VectorCGRA (`ArchParser.py`): expects `cgra_defaults` with `configMemSize`.
  - dataflow / Neura (`ArchParser.cpp`): expects `per_cgra_defaults` with
    `ctrl_mem_items` and `base_topology`.

This module keeps both formats in sync from a single CGRA-Flow configuration model.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Iterable, Mapping, Optional, Sequence, Union

import yaml

from common.constants import fuTypeList


class FlowList(list):
    """List subclass serialized in YAML flow style (e.g. `["add", "mul"]`)."""


def _flow_list_representer(dumper: yaml.Dumper, data: FlowList) -> yaml.SequenceNode:
    return dumper.represent_sequence("tag:yaml.org,2002:seq", data, flow_style=True)


yaml.add_representer(FlowList, _flow_list_representer)


def _is_tile_object(obj: Any) -> bool:
    """Returns True if `obj` represents a CGRA tile (and not a DataSPM)."""
    return hasattr(obj, "dimX") and hasattr(obj, "dimY") and not hasattr(obj, "numOfReadPorts")


def _extract_enabled_fu_types(tile: Any, default_fu_types: Sequence[str]) -> list[str]:
    """Returns ordered enabled FU types for a tile."""
    fu_dict = getattr(tile, "fuDict", {})
    return [fu for fu in default_fu_types if fu_dict.get(fu, 0) == 1]


def _is_default_fus(tile: Any, default_fu_types: Sequence[str]) -> bool:
    if hasattr(tile, "isDefaultFus") and list(default_fu_types) == list(fuTypeList):
        return bool(tile.isDefaultFus())
    fu_dict = getattr(tile, "fuDict", {})
    return all(fu_dict.get(fu, 0) == 1 for fu in default_fu_types)


def build_vector_cgra_arch_dict(
    multi_cgra_param: Any,
    *,
    topology: str = "mesh",
    mem_capacity: int = 256,
    data_bitwidth: int = 32,
    vector_lanes: int = 4,
    cgra_rows: Optional[int] = None,
    cgra_cols: Optional[int] = None,
    config_mem_size: Optional[int] = None,
    per_bank_sram: Optional[int] = None,
    num_registers: int = 16,
    default_fu_types: Optional[Sequence[str]] = None,
) -> dict[str, Any]:
    """Builds the Multi-CGRA architecture YAML dict expected by VectorCGRA's ArchParser."""
    fu_types = list(default_fu_types) if default_fu_types is not None else list(fuTypeList)
    ref_cgra = multi_cgra_param.getCgraParam(0, 0)

    resolved_cgra_rows = cgra_rows if cgra_rows is not None else int(ref_cgra.rows)
    resolved_cgra_cols = cgra_cols if cgra_cols is not None else int(ref_cgra.columns)
    resolved_cfg_mem = (
        config_mem_size if config_mem_size is not None else int(ref_cgra.configMemSize)
    )
    resolved_sram = (
        per_bank_sram if per_bank_sram is not None else int(getattr(ref_cgra, "dataMemSize", 4))
    )

    data: dict[str, Any] = {
        "architecture": {
            "name": "NeuraMultiCgra",
            "version": "1.0",
        },
        "multi_cgra_defaults": {
            "base_topology": topology,
            "rows": int(multi_cgra_param.rows),
            "columns": int(multi_cgra_param.cols),
            "memory": {
                "capacity": int(mem_capacity),
                "data bitwidth": int(data_bitwidth),
                "vector lanes": int(vector_lanes),
            },
        },
        "cgra_defaults": {
            "rows": int(resolved_cgra_rows),
            "columns": int(resolved_cgra_cols),
            "configMemSize": int(resolved_cfg_mem),
            "per bank sram": int(resolved_sram),
        },
        "tile_defaults": {
            "num_registers": int(num_registers),
            "fu_types": FlowList(fu_types),
        },
    }

    link_overrides: list[dict[str, Any]] = []
    tile_overrides: list[dict[str, Any]] = []

    for r in range(int(multi_cgra_param.rows)):
        for c in range(int(multi_cgra_param.cols)):
            target_cgra = multi_cgra_param.getCgraParam(r, c)
            for link in getattr(target_cgra, "templateLinks", []):
                if getattr(link, "disabled", False):
                    src = link.srcTile
                    dst = link.dstTile
                    if _is_tile_object(src) and _is_tile_object(dst):
                        link_overrides.append(
                            {
                                "src_cgra_x": c,
                                "src_cgra_y": r,
                                "dst_cgra_x": c,
                                "dst_cgra_y": r,
                                "src_tile_x": int(src.dimX),
                                "src_tile_y": int(src.dimY),
                                "dst_tile_x": int(dst.dimX),
                                "dst_tile_y": int(dst.dimY),
                                "existence": False,
                            }
                        )

            for tile in getattr(target_cgra, "tiles", []):
                if getattr(tile, "disabled", False):
                    tile_overrides.append(
                        {
                            "cgra_x": c,
                            "cgra_y": r,
                            "tile_x": int(tile.dimX),
                            "tile_y": int(tile.dimY),
                            "existence": False,
                        }
                    )
                elif not _is_default_fus(tile, fu_types):
                    tile_overrides.append(
                        {
                            "cgra_x": c,
                            "cgra_y": r,
                            "tile_x": int(tile.dimX),
                            "tile_y": int(tile.dimY),
                            "fu_types": FlowList(_extract_enabled_fu_types(tile, fu_types)),
                            "existence": True,
                        }
                    )

    if link_overrides:
        data["link_overrides"] = link_overrides
    if tile_overrides:
        data["tile_overrides"] = tile_overrides

    return data


def build_neura_arch_dict(
    cgra_param: Any,
    *,
    topology: str = "mesh",
    num_registers: int = 32,
    link_latency: int = 1,
    link_bandwidth: int = 32,
    default_fu_types: Optional[Sequence[str]] = None,
) -> dict[str, Any]:
    """Builds a Neura (`dataflow`) architecture specification dict from a single CGRAParam."""
    fu_types = list(default_fu_types) if default_fu_types is not None else list(fuTypeList)
    ctrl_mem_items = max(int(getattr(cgra_param, "configMemSize", 20)), 1)

    data: dict[str, Any] = {
        "architecture": {
            "name": "NeuraMultiCgra",
            "version": "1.0",
        },
        "multi_cgra_defaults": {
            "base_topology": topology,
            "rows": 1,
            "columns": 1,
        },
        "per_cgra_defaults": {
            "rows": int(cgra_param.rows),
            "columns": int(cgra_param.columns),
            "ctrl_mem_items": ctrl_mem_items,
            "base_topology": topology,
        },
        "tile_defaults": {
            "num_registers": int(num_registers),
            "fu_types": FlowList(fu_types),
        },
        "link_defaults": {
            "latency": int(link_latency),
            "bandwidth": int(link_bandwidth),
        },
    }

    link_overrides: list[dict[str, Any]] = []
    for link in getattr(cgra_param, "templateLinks", []):
        if getattr(link, "disabled", False):
            src = link.srcTile
            dst = link.dstTile
            if _is_tile_object(src) and _is_tile_object(dst):
                link_overrides.append(
                    {
                        "src_cgra_x": 0,
                        "src_cgra_y": 0,
                        "dst_cgra_x": 0,
                        "dst_cgra_y": 0,
                        "src_tile_x": int(src.dimX),
                        "src_tile_y": int(src.dimY),
                        "dst_tile_x": int(dst.dimX),
                        "dst_tile_y": int(dst.dimY),
                        "existence": False,
                    }
                )

    tile_overrides: list[dict[str, Any]] = []
    for tile in getattr(cgra_param, "tiles", []):
        if getattr(tile, "disabled", False):
            tile_overrides.append(
                {
                    "cgra_x": 0,
                    "cgra_y": 0,
                    "tile_x": int(tile.dimX),
                    "tile_y": int(tile.dimY),
                    "existence": False,
                }
            )
        elif not _is_default_fus(tile, fu_types):
            tile_overrides.append(
                {
                    "cgra_x": 0,
                    "cgra_y": 0,
                    "tile_x": int(tile.dimX),
                    "tile_y": int(tile.dimY),
                    "fu_types": FlowList(_extract_enabled_fu_types(tile, fu_types)),
                    "num_registers": int(num_registers),
                    "existence": True,
                }
            )

    if link_overrides:
        data["link_overrides"] = link_overrides
    if tile_overrides:
        data["tile_overrides"] = tile_overrides

    return data


def convert_vector_cgra_to_neura_arch(
    arch_data: Mapping[str, Any],
    *,
    cgra_x: int = 0,
    cgra_y: int = 0,
    single_cgra: bool = True,
    min_registers: int = 32,
    link_latency: int = 1,
    link_bandwidth: int = 32,
) -> dict[str, Any]:
    """Converts a VectorCGRA `arch.yaml` mapping into a `dataflow` Neura architecture dict.

    Translates:
      - `cgra_defaults` -> `per_cgra_defaults`
      - `configMemSize` -> `ctrl_mem_items`
      - Filters/rebases `tile_overrides` and `link_overrides` to `(0, 0)` when
        `single_cgra=True`.
    """
    mc = dict(arch_data.get("multi_cgra_defaults", {}))
    topology = str(mc.get("base_topology", "mesh"))

    # Accept either `per_cgra_defaults` or VectorCGRA's `cgra_defaults`.
    raw_per_cgra = arch_data.get("per_cgra_defaults") or arch_data.get("cgra_defaults") or {}
    per_cgra_rows = int(raw_per_cgra.get("rows", 4))
    per_cgra_cols = int(raw_per_cgra.get("columns", 4))
    ctrl_mem_items = int(
        raw_per_cgra.get("ctrl_mem_items", raw_per_cgra.get("configMemSize", 20))
    )
    per_cgra_topo = str(raw_per_cgra.get("base_topology", topology))

    raw_tile_defaults = arch_data.get("tile_defaults") or {}
    num_regs = max(int(raw_tile_defaults.get("num_registers", min_registers)), min_registers)
    raw_fus: Iterable[str] = raw_tile_defaults.get("fu_types") or fuTypeList
    fu_types = FlowList(list(raw_fus))

    raw_link_defaults = arch_data.get("link_defaults") or {}
    data: dict[str, Any] = {
        "architecture": dict(
            arch_data.get("architecture", {"name": "NeuraMultiCgra", "version": "1.0"})
        ),
        "multi_cgra_defaults": {
            "base_topology": topology,
            "rows": 1 if single_cgra else int(mc.get("rows", 1)),
            "columns": 1 if single_cgra else int(mc.get("columns", 1)),
        },
        "per_cgra_defaults": {
            "rows": per_cgra_rows,
            "columns": per_cgra_cols,
            "ctrl_mem_items": ctrl_mem_items,
            "base_topology": per_cgra_topo,
        },
        "tile_defaults": {
            "num_registers": num_regs,
            "fu_types": fu_types,
        },
        "link_defaults": {
            "latency": int(raw_link_defaults.get("latency", link_latency)),
            "bandwidth": int(raw_link_defaults.get("bandwidth", link_bandwidth)),
        },
    }

    tile_overrides: list[dict[str, Any]] = []
    for ov in arch_data.get("tile_overrides") or []:
        ov_x = int(ov.get("cgra_x", 0))
        ov_y = int(ov.get("cgra_y", 0))
        if single_cgra and (ov_x != cgra_x or ov_y != cgra_y):
            continue
        entry = dict(ov)
        if single_cgra:
            entry["cgra_x"] = 0
            entry["cgra_y"] = 0
        if "fu_types" in entry and entry["fu_types"] is not None:
            entry["fu_types"] = FlowList(list(entry["fu_types"]))
        tile_overrides.append(entry)

    link_overrides: list[dict[str, Any]] = []
    for ov in arch_data.get("link_overrides") or []:
        sx = int(ov.get("src_cgra_x", 0))
        sy = int(ov.get("src_cgra_y", 0))
        dx = int(ov.get("dst_cgra_x", 0))
        dy = int(ov.get("dst_cgra_y", 0))
        if single_cgra and not (sx == cgra_x and sy == cgra_y and dx == cgra_x and dy == cgra_y):
            continue
        entry = dict(ov)
        if single_cgra:
            entry["src_cgra_x"] = 0
            entry["src_cgra_y"] = 0
            entry["dst_cgra_x"] = 0
            entry["dst_cgra_y"] = 0
        link_overrides.append(entry)

    if link_overrides:
        data["link_overrides"] = link_overrides
    if tile_overrides:
        data["tile_overrides"] = tile_overrides

    return data


def dump_yaml(data: Mapping[str, Any], yaml_path: Union[str, Path]) -> Path:
    """Writes a dict to a YAML file, creating parent directories if needed."""
    path = Path(yaml_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        yaml.dump(dict(data), fh, sort_keys=False, default_flow_style=False)
    return path


def load_yaml(yaml_path: Union[str, Path]) -> dict[str, Any]:
    """Reads a YAML file into a dict."""
    with Path(yaml_path).open("r", encoding="utf-8") as fh:
        loaded = yaml.safe_load(fh)
    return loaded if isinstance(loaded, dict) else {}
