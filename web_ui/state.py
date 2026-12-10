"""Headless Multi-CGRA and CGRA architecture state model for the local Web UI.

Wraps `common.cgra_multi_param.MultiCGRAParam` and `common.cgra_param.CGRAParam`
without any Tkinter dependency, applying edits immediately (no manual Update step).
"""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any, Optional

import yaml

from common.arch_yaml import build_neura_arch_dict, build_vector_cgra_arch_dict
from common.cgra_multi_param import MultiCGRAParam
from common.cgra_param import CGRAParam
from common.cgra_param_link import ParamLink
from common.cgra_param_spm import ParamSPM
from common.cgra_param_tile import ParamTile
from common.constants import (
    CGRA_COLS,
    CGRA_ROWS,
    COLS,
    CONFIG_MEM_SIZE,
    DATA_MEM_SIZE,
    PORT_EAST,
    PORT_NORTH,
    PORT_NORTHEAST,
    PORT_NORTHWEST,
    PORT_SOUTH,
    PORT_SOUTHEAST,
    PORT_SOUTHWEST,
    PORT_WEST,
    ROWS,
    fuTypeList,
    xbarPort2Type,
    xbarType2Port,
    xbarTypeList,
)

TILE_SIZE = 70
LINK_GAP = 40


def _populate_cgra_param(cgra: CGRAParam) -> CGRAParam:
    """Initializes tiles, mesh links, and DataSPM ports on a CGRAParam instance."""
    rows = int(cgra.rows)
    cols = int(cgra.columns)

    tiles_grid: list[list[ParamTile]] = []
    for y in range(rows):
        row_tiles: list[ParamTile] = []
        for x in range(cols):
            tid = y * cols + x
            pos_x = x * (TILE_SIZE + LINK_GAP)
            pos_y = (rows - 1 - y) * (TILE_SIZE + LINK_GAP)
            row_tiles.append(ParamTile(tid, x, y, pos_x, pos_y, TILE_SIZE, TILE_SIZE))
        tiles_grid.append(row_tiles)
    cgra.initTiles(tiles_grid)

    spm = ParamSPM(0, rows, rows)
    cgra.initDataSPM(spm)

    links: list[ParamLink] = []
    # Tile-to-tile orthogonal + diagonal links
    for y in range(rows):
        for x in range(cols):
            src = cgra.getTileOfDim(x, y)
            neighbors = [
                (x + 1, y, PORT_EAST, PORT_WEST),
                (x - 1, y, PORT_WEST, PORT_EAST),
                (x, y + 1, PORT_NORTH, PORT_SOUTH),
                (x, y - 1, PORT_SOUTH, PORT_NORTH),
                (x + 1, y + 1, PORT_NORTHEAST, PORT_SOUTHWEST),
                (x - 1, y + 1, PORT_NORTHWEST, PORT_SOUTHEAST),
                (x + 1, y - 1, PORT_SOUTHEAST, PORT_NORTHWEST),
                (x - 1, y - 1, PORT_SOUTHWEST, PORT_NORTHEAST),
            ]
            for nx, ny, src_port, dst_port in neighbors:
                if 0 <= nx < cols and 0 <= ny < rows:
                    dst = cgra.getTileOfDim(nx, ny)
                    link = ParamLink(src, dst, src_port, dst_port)
                    # By default, diagonal links are disabled (standard mesh), matching mode_dark_light.py
                    if src_port in (PORT_NORTHEAST, PORT_NORTHWEST, PORT_SOUTHEAST, PORT_SOUTHWEST):
                        link.disabled = True
                        src.xbarDict[xbarPort2Type[src_port]] = 0
                    src.setOutLink(src_port, link)
                    dst.setInLink(dst_port, link)
                    links.append(link)

    # DataSPM <-> left-column tiles (x == 0)
    for y in range(rows):
        tile = cgra.getTileOfDim(0, y)
        from_mem = ParamLink(spm, tile, y, PORT_WEST)
        to_mem = ParamLink(tile, spm, PORT_WEST, y)
        spm.setOutLink(y, from_mem)
        spm.setInLink(y, to_mem)
        tile.fromMem = from_mem
        tile.toMem = to_mem
        links.append(from_mem)
        links.append(to_mem)

    cgra.initTemplateLinks(links)
    cgra.updateLinks()
    cgra.updateTiles()
    return cgra


class WorkspaceState:
    """Thread-safe workspace state backing the local CGRA-Flow Web UI."""

    def __init__(self, repo_root: Path):
        self.repo_root = Path(repo_root).resolve()
        self.lock = threading.RLock()

        self.topology: str = "mesh"
        self.mem_capacity: int = 256
        self.data_bitwidth: int = 32
        self.vector_lanes: int = 4
        self.num_registers: int = 32

        self.multi_cgra = self._build_multi_cgra(CGRA_ROWS, CGRA_COLS)

        # Mapping state
        default_fir = self.repo_root / "fir.cpp"
        self.app_path: str = str(default_fir) if default_fir.is_file() else ""
        self.compiled_ir_path: str = ""
        self.kernels: list[str] = []
        self.selected_kernel: str = ""
        self.mapping_strategy: str = "heuristic"
        self.target_cgra_id: int = 0
        self.dfg_info: Optional[dict[str, Any]] = None
        self.mapping_result: Optional[dict[str, Any]] = None

        # Verification / Synthesis / Layout state
        self.verilog_code: str = ""
        self.verilog_file: str = ""
        self.synthesis_result: Optional[dict[str, Any]] = None
        self.layout_platform: str = "nangate45"
        default_sdc = self.repo_root / "docker" / "constraint.sdc"
        default_mk = self.repo_root / "docker" / "config.mk"
        self.constraint_file: str = str(default_sdc) if default_sdc.is_file() else ""
        self.config_file: str = str(default_mk) if default_mk.is_file() else ""
        self.layout_image_path: str = ""

    def _build_multi_cgra(
        self,
        multi_rows: int,
        multi_cols: int,
        *,
        cgra_rows: int = ROWS,
        cgra_cols: int = COLS,
        config_mem_size: int = CONFIG_MEM_SIZE,
        data_mem_size: int = DATA_MEM_SIZE,
    ) -> MultiCGRAParam:
        mc = MultiCGRAParam(multi_rows, multi_cols)
        for r in range(multi_rows):
            for c in range(multi_cols):
                cgra = CGRAParam(cgra_rows, cgra_cols, config_mem_size, data_mem_size)
                _populate_cgra_param(cgra)
                mc.cgras[r][c] = cgra
        mc.setSelectedCgra(0, 0)
        return mc

    @property
    def selected_cgra(self) -> CGRAParam:
        return self.multi_cgra.getSelectedCgra()

    def get_cgra_by_id(self, cgra_id: int) -> CGRAParam:
        cols = int(self.multi_cgra.cols)
        rows = int(self.multi_cgra.rows)
        if cols <= 0 or rows <= 0:
            return self.selected_cgra
        clamped = max(0, min(int(cgra_id), rows * cols - 1))
        r, c = divmod(clamped, cols)
        return self.multi_cgra.getCgraParam(r, c)

    def update_multi_cgra(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            new_rows = int(payload.get("rows", self.multi_cgra.rows))
            new_cols = int(payload.get("cols", self.multi_cgra.cols))
            new_rows = max(1, min(new_rows, 8))
            new_cols = max(1, min(new_cols, 8))

            if "topology" in payload and payload["topology"] in ("mesh", "ring", "king_mesh"):
                self.topology = payload["topology"]
            if "mem_capacity" in payload:
                self.mem_capacity = max(1, int(payload["mem_capacity"]))
            if "data_bitwidth" in payload:
                self.data_bitwidth = max(8, int(payload["data_bitwidth"]))
            if "vector_lanes" in payload:
                self.vector_lanes = max(1, int(payload["vector_lanes"]))

            if new_rows != self.multi_cgra.rows or new_cols != self.multi_cgra.cols:
                ref = self.selected_cgra
                old_sel_r = min(self.multi_cgra.selected_row, new_rows - 1)
                old_sel_c = min(self.multi_cgra.selected_col, new_cols - 1)
                new_mc = MultiCGRAParam(new_rows, new_cols)
                for r in range(new_rows):
                    for c in range(new_cols):
                        if r < self.multi_cgra.rows and c < self.multi_cgra.cols:
                            new_mc.cgras[r][c] = self.multi_cgra.cgras[r][c]
                        else:
                            cg = CGRAParam(ref.rows, ref.columns, ref.configMemSize, ref.dataMemSize)
                            _populate_cgra_param(cg)
                            new_mc.cgras[r][c] = cg
                new_mc.setSelectedCgra(old_sel_r, old_sel_c)
                self.multi_cgra = new_mc
                self.target_cgra_id = min(self.target_cgra_id, new_rows * new_cols - 1)

            if "selected_row" in payload or "selected_col" in payload:
                sr = max(0, min(int(payload.get("selected_row", self.multi_cgra.selected_row)), self.multi_cgra.rows - 1))
                sc = max(0, min(int(payload.get("selected_col", self.multi_cgra.selected_col)), self.multi_cgra.cols - 1))
                self.multi_cgra.setSelectedCgra(sr, sc)

            return self.to_dict()

    def update_cgra(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            cgra = self.selected_cgra
            new_rows = max(1, min(int(payload.get("rows", cgra.rows)), 16))
            new_cols = max(1, min(int(payload.get("columns", cgra.columns)), 16))
            cfg_mem = max(1, int(payload.get("config_mem_size", cgra.configMemSize)))
            data_mem = max(1, int(payload.get("data_mem_size", cgra.dataMemSize)))
            if "num_registers" in payload:
                self.num_registers = max(1, int(payload["num_registers"]))

            if new_rows != cgra.rows or new_cols != cgra.columns:
                rebuilt = CGRAParam(new_rows, new_cols, cfg_mem, data_mem)
                _populate_cgra_param(rebuilt)
                sr, sc = self.multi_cgra.selected_row, self.multi_cgra.selected_col
                self.multi_cgra.cgras[sr][sc] = rebuilt
                self.multi_cgra.setSelectedCgra(sr, sc)
            else:
                cgra.updateMemSize(cfg_mem, data_mem)

            return self.to_dict()

    def reset_cgra(self) -> dict[str, Any]:
        with self.lock:
            cgra = self.selected_cgra
            rebuilt = CGRAParam(cgra.rows, cgra.columns, cgra.configMemSize, cgra.dataMemSize)
            _populate_cgra_param(rebuilt)
            sr, sc = self.multi_cgra.selected_row, self.multi_cgra.selected_col
            self.multi_cgra.cgras[sr][sc] = rebuilt
            self.multi_cgra.setSelectedCgra(sr, sc)
            return self.to_dict()

    def update_tile(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            cgra = self.selected_cgra
            tile_id = int(payload["tile_id"])
            tile = cgra.getTileOfID(tile_id)
            if tile is None:
                raise ValueError(f"Tile {tile_id} not found")

            if "disabled" in payload:
                tile.disabled = bool(payload["disabled"])

            if "fu_dict" in payload and isinstance(payload["fu_dict"], dict):
                for fu_name, enabled in payload["fu_dict"].items():
                    if fu_name in tile.fuDict:
                        tile.fuDict[fu_name] = 1 if enabled else 0

            if "xbar_dict" in payload and isinstance(payload["xbar_dict"], dict):
                for xbar_name, enabled in payload["xbar_dict"].items():
                    if xbar_name in tile.xbarDict:
                        val = 1 if enabled else 0
                        tile.xbarDict[xbar_name] = val
                        port = xbarType2Port[xbar_name]
                        if port in tile.outLinks:
                            tile.outLinks[port].disabled = not bool(val)

            cgra.updateLinks()
            cgra.updateTiles()
            return self.to_dict()

    def update_link(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            cgra = self.selected_cgra
            src_id = int(payload["src_id"])
            dst_id = int(payload["dst_id"])
            disabled = bool(payload["disabled"])
            for link in cgra.templateLinks:
                if link.isFromMem() or link.isToMem():
                    continue
                if link.srcTile.ID == src_id and link.dstTile.ID == dst_id:
                    link.disabled = disabled
                    port_name = xbarPort2Type.get(link.srcPort)
                    if port_name:
                        link.srcTile.xbarDict[port_name] = 0 if disabled else 1
                    break
            cgra.updateLinks()
            return self.to_dict()

    def update_spm(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            cgra = self.selected_cgra
            if "data_mem_size" in payload:
                cgra.dataMemSize = max(1, int(payload["data_mem_size"]))
            if "port" in payload and "disabled" in payload:
                port = int(payload["port"])
                disabled = bool(payload["disabled"])
                spm = cgra.dataSPM
                if port in spm.inLinks:
                    spm.inLinks[port].disabled = disabled
                if port in spm.outLinks:
                    spm.outLinks[port].disabled = disabled
            return self.to_dict()

    def apply_ai_config(self, cfg: dict[str, Any]) -> dict[str, Any]:
        """Applies an AI-recommended configuration preset live."""
        with self.lock:
            mc_rows = max(1, min(int(cfg.get("multi_cgra_rows", self.multi_cgra.rows)), 8))
            mc_cols = max(1, min(int(cfg.get("multi_cgra_columns", self.multi_cgra.cols)), 8))
            cgra_rows = max(1, min(int(cfg.get("cgra_rows", self.selected_cgra.rows)), 16))
            cgra_cols = max(1, min(int(cfg.get("cgra_columns", self.selected_cgra.columns)), 16))
            cfg_mem = max(1, int(cfg.get("configMemSize", self.selected_cgra.configMemSize)))
            spm_kb = max(1, int(cfg.get("data_spm_kb", self.selected_cgra.dataMemSize)))

            self.multi_cgra = self._build_multi_cgra(
                mc_rows,
                mc_cols,
                cgra_rows=cgra_rows,
                cgra_cols=cgra_cols,
                config_mem_size=cfg_mem,
                data_mem_size=spm_kb,
            )

            fu_types = cfg.get("fu_types")
            if isinstance(fu_types, list) and fu_types:
                enabled_set = set(fu_types)
                for r in range(mc_rows):
                    for c in range(mc_cols):
                        cg = self.multi_cgra.getCgraParam(r, c)
                        for tile in cg.tiles:
                            for fu in fuTypeList:
                                tile.fuDict[fu] = 1 if fu in enabled_set else 0
            return self.to_dict()

    def build_vector_arch_yaml(self) -> str:
        with self.lock:
            ref = self.selected_cgra
            data = build_vector_cgra_arch_dict(
                self.multi_cgra,
                topology=self.topology,
                mem_capacity=self.mem_capacity,
                data_bitwidth=self.data_bitwidth,
                vector_lanes=self.vector_lanes,
                cgra_rows=ref.rows,
                cgra_cols=ref.columns,
                config_mem_size=ref.configMemSize,
                per_bank_sram=ref.dataMemSize,
                num_registers=self.num_registers,
            )
            return yaml.dump(data, sort_keys=False, default_flow_style=False)

    def build_neura_arch_yaml(self, cgra_id: Optional[int] = None) -> str:
        with self.lock:
            target = self.selected_cgra if cgra_id is None else self.get_cgra_by_id(cgra_id)
            data = build_neura_arch_dict(
                target,
                topology=self.topology,
                num_registers=self.num_registers,
            )
            return yaml.dump(data, sort_keys=False, default_flow_style=False)

    def _serialize_cgra(self, cgra: CGRAParam) -> dict[str, Any]:
        tiles = []
        for t in cgra.tiles:
            tiles.append(
                {
                    "id": int(t.ID),
                    "x": int(t.dimX),
                    "y": int(t.dimY),
                    "disabled": bool(t.disabled),
                    "fu_dict": {k: int(v) for k, v in t.fuDict.items()},
                    "xbar_dict": {k: int(v) for k, v in t.xbarDict.items()},
                }
            )

        links = []
        for lk in cgra.templateLinks:
            if lk.isFromMem() or lk.isToMem():
                continue
            links.append(
                {
                    "src_id": int(lk.srcTile.ID),
                    "dst_id": int(lk.dstTile.ID),
                    "src_x": int(lk.srcTile.dimX),
                    "src_y": int(lk.srcTile.dimY),
                    "dst_x": int(lk.dstTile.dimX),
                    "dst_y": int(lk.dstTile.dimY),
                    "src_port": xbarPort2Type.get(lk.srcPort, ""),
                    "disabled": bool(lk.disabled),
                }
            )

        spm_ports = []
        spm = cgra.dataSPM
        for port in range(spm.numOfReadPorts):
            in_lk = spm.inLinks.get(port)
            out_lk = spm.outLinks.get(port)
            disabled = bool(
                (in_lk.disabled if in_lk else True) and (out_lk.disabled if out_lk else True)
            )
            spm_ports.append({"port": port, "disabled": disabled})

        return {
            "rows": int(cgra.rows),
            "columns": int(cgra.columns),
            "config_mem_size": int(cgra.configMemSize),
            "data_mem_size": int(cgra.dataMemSize),
            "num_registers": int(self.num_registers),
            "error_message": cgra.getErrorMessage(),
            "tiles": tiles,
            "links": links,
            "spm": {
                "size_kb": int(cgra.dataMemSize),
                "read_ports": int(spm.getNumOfValidReadPorts()),
                "write_ports": int(spm.getNumOfValidWritePorts()),
                "ports": spm_ports,
            },
        }

    def to_dict(self) -> dict[str, Any]:
        with self.lock:
            grid = []
            for r in range(self.multi_cgra.rows):
                row_items = []
                for c in range(self.multi_cgra.cols):
                    cg = self.multi_cgra.getCgraParam(r, c)
                    disabled_tiles = sum(1 for t in cg.tiles if t.disabled)
                    row_items.append(
                        {
                            "id": r * self.multi_cgra.cols + c,
                            "row": r,
                            "col": c,
                            "rows": int(cg.rows),
                            "columns": int(cg.columns),
                            "disabled_tiles": disabled_tiles,
                        }
                    )
                grid.append(row_items)

            return {
                "constants": {
                    "fu_types": list(fuTypeList),
                    "xbar_types": list(xbarTypeList),
                },
                "multi_cgra": {
                    "rows": int(self.multi_cgra.rows),
                    "cols": int(self.multi_cgra.cols),
                    "selected_row": int(self.multi_cgra.selected_row),
                    "selected_col": int(self.multi_cgra.selected_col),
                    "selected_id": int(self.multi_cgra.getSelectedCgraId()),
                    "topology": self.topology,
                    "mem_capacity": int(self.mem_capacity),
                    "data_bitwidth": int(self.data_bitwidth),
                    "vector_lanes": int(self.vector_lanes),
                    "grid": grid,
                },
                "cgra": self._serialize_cgra(self.selected_cgra),
                "mapping": {
                    "app_path": self.app_path,
                    "compiled_ir_path": self.compiled_ir_path,
                    "kernels": list(self.kernels),
                    "selected_kernel": self.selected_kernel,
                    "mapping_strategy": self.mapping_strategy,
                    "target_cgra_id": int(self.target_cgra_id),
                    "dfg": self.dfg_info,
                    "result": self.mapping_result,
                },
                "verification": {
                    "verilog_code": self.verilog_code,
                    "verilog_file": self.verilog_file,
                    "synthesis": self.synthesis_result,
                },
                "layout": {
                    "platform": self.layout_platform,
                    "constraint_file": self.constraint_file,
                    "config_file": self.config_file,
                    "image_path": self.layout_image_path,
                },
            }
