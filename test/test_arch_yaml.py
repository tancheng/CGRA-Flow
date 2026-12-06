"""Unit and schema-compatibility tests for common/arch_yaml.py."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from common.arch_yaml import (
    build_neura_arch_dict,
    build_vector_cgra_arch_dict,
    convert_vector_cgra_to_neura_arch,
    dump_yaml,
    load_yaml,
)
from common.cgra_param_link import ParamLink
from common.cgra_param_spm import ParamSPM
from common.cgra_param_tile import ParamTile
from common.constants import (
    PORT_EAST,
    PORT_NORTH,
    PORT_SOUTH,
    PORT_WEST,
    fuTypeList,
)


class _DummyCGRA:
    """Minimal headless CGRA model matching CGRAParam's attributes."""

    def __init__(self, rows: int = 4, columns: int = 4, config_mem_size: int = 16, data_mem_size: int = 4):
        self.rows = rows
        self.columns = columns
        self.configMemSize = config_mem_size
        self.dataMemSize = data_mem_size
        self.tiles: list[ParamTile] = []
        self.templateLinks: list[ParamLink] = []
        self.dataSPM = ParamSPM(50, rows, rows)

        for y in range(rows):
            for x in range(columns):
                tid = y * columns + x
                self.tiles.append(ParamTile(tid, x, y, x * 110, y * 110, 70, 70))

        tile_by_xy = {(t.dimX, t.dimY): t for t in self.tiles}
        for y in range(rows):
            for x in range(columns):
                src = tile_by_xy[(x, y)]
                if x + 1 < columns:
                    dst = tile_by_xy[(x + 1, y)]
                    self.templateLinks.append(ParamLink(src, dst, PORT_EAST, PORT_WEST))
                    self.templateLinks.append(ParamLink(dst, src, PORT_WEST, PORT_EAST))
                if y + 1 < rows:
                    dst = tile_by_xy[(x, y + 1)]
                    self.templateLinks.append(ParamLink(src, dst, PORT_NORTH, PORT_SOUTH))
                    self.templateLinks.append(ParamLink(dst, src, PORT_SOUTH, PORT_NORTH))
            # Connect left column to DataSPM to verify SPM links are excluded from tile link_overrides.
            left = tile_by_xy[(0, y)]
            self.templateLinks.append(ParamLink(self.dataSPM, left, y, PORT_WEST))
            self.templateLinks.append(ParamLink(left, self.dataSPM, PORT_WEST, y))

    def tile_at(self, x: int, y: int) -> ParamTile:
        return next(t for t in self.tiles if t.dimX == x and t.dimY == y)


class _DummyMultiCGRA:
    def __init__(self, mc_rows: int = 2, mc_cols: int = 2, cgra_rows: int = 4, cgra_cols: int = 4):
        self.rows = mc_rows
        self.cols = mc_cols
        self.cgras = [
            [_DummyCGRA(cgra_rows, cgra_cols) for _ in range(mc_cols)]
            for _ in range(mc_rows)
        ]

    def getCgraParam(self, row: int, col: int) -> _DummyCGRA:
        return self.cgras[row][col]


def test_build_neura_arch_dict_default_uses_per_cgra_defaults():
    cgra = _DummyCGRA(rows=4, columns=4, config_mem_size=20)
    arch = build_neura_arch_dict(cgra, topology="mesh", num_registers=32)

    assert "cgra_defaults" not in arch
    assert arch["multi_cgra_defaults"] == {"base_topology": "mesh", "rows": 1, "columns": 1}
    assert arch["per_cgra_defaults"] == {
        "rows": 4,
        "columns": 4,
        "ctrl_mem_items": 20,
        "base_topology": "mesh",
    }
    assert arch["tile_defaults"]["num_registers"] == 32
    assert list(arch["tile_defaults"]["fu_types"]) == list(fuTypeList)
    assert arch["link_defaults"] == {"latency": 1, "bandwidth": 32}
    assert "tile_overrides" not in arch
    assert "link_overrides" not in arch


def test_build_neura_arch_dict_captures_tile_and_link_overrides():
    cgra = _DummyCGRA(rows=4, columns=4, config_mem_size=16)
    # Disable tile (1, 1)
    cgra.tile_at(1, 1).disabled = True
    # Customize FUs on tile (2, 0)
    t20 = cgra.tile_at(2, 0)
    t20.fuDict["fdiv"] = 0
    t20.fuDict["vfmul"] = 0
    # Disable one tile-to-tile link and one SPM link
    tile_link = next(
        lk for lk in cgra.templateLinks
        if not lk.isFromMem() and not lk.isToMem()
        and lk.srcTile.dimX == 0 and lk.srcTile.dimY == 0
        and lk.dstTile.dimX == 1 and lk.dstTile.dimY == 0
    )
    tile_link.disabled = True
    spm_link = next(lk for lk in cgra.templateLinks if lk.isFromMem())
    spm_link.disabled = True

    arch = build_neura_arch_dict(cgra)

    tile_ovs = arch["tile_overrides"]
    assert len(tile_ovs) == 2
    disabled_ov = next(ov for ov in tile_ovs if not ov["existence"])
    assert disabled_ov == {"cgra_x": 0, "cgra_y": 0, "tile_x": 1, "tile_y": 1, "existence": False}

    custom_ov = next(ov for ov in tile_ovs if ov["existence"])
    assert custom_ov["tile_x"] == 2 and custom_ov["tile_y"] == 0
    assert "fdiv" not in custom_ov["fu_types"]
    assert "vfmul" not in custom_ov["fu_types"]
    assert "add" in custom_ov["fu_types"]

    # SPM link must be ignored; only tile-to-tile disabled link is exported.
    link_ovs = arch["link_overrides"]
    assert link_ovs == [
        {
            "src_cgra_x": 0,
            "src_cgra_y": 0,
            "dst_cgra_x": 0,
            "dst_cgra_y": 0,
            "src_tile_x": 0,
            "src_tile_y": 0,
            "dst_tile_x": 1,
            "dst_tile_y": 0,
            "existence": False,
        }
    ]


def test_convert_vector_cgra_to_neura_arch_rebases_selected_cgra(tmp_path: Path):
    mc = _DummyMultiCGRA(mc_rows=2, mc_cols=2, cgra_rows=4, cgra_cols=4)
    # Disable tile (3, 3) on CGRA (row=0, col=1) -> (cgra_x=1, cgra_y=0)
    mc.getCgraParam(0, 1).tile_at(3, 3).disabled = True
    # Disable tile (0, 0) on CGRA (row=1, col=0) -> should be filtered out when selecting (1, 0)
    mc.getCgraParam(1, 0).tile_at(0, 0).disabled = True

    vec_arch = build_vector_cgra_arch_dict(mc, config_mem_size=24)
    vec_yaml_path = dump_yaml(vec_arch, tmp_path / "arch.yaml")
    reloaded = load_yaml(vec_yaml_path)

    neura_arch = convert_vector_cgra_to_neura_arch(reloaded, cgra_x=1, cgra_y=0, single_cgra=True)
    assert "cgra_defaults" not in neura_arch
    assert neura_arch["multi_cgra_defaults"]["rows"] == 1
    assert neura_arch["multi_cgra_defaults"]["columns"] == 1
    assert neura_arch["per_cgra_defaults"]["ctrl_mem_items"] == 24
    assert neura_arch["tile_overrides"] == [
        {"cgra_x": 0, "cgra_y": 0, "tile_x": 3, "tile_y": 3, "existence": False}
    ]


def test_vector_cgra_arch_parser_accepts_generated_arch_yaml(tmp_path: Path):
    """Verifies generated arch.yaml is accepted by VectorCGRA's real ArchParser."""
    ArchParser = pytest.importorskip("VectorCGRA.multi_cgra.arch_parser.ArchParser").ArchParser

    mc = _DummyMultiCGRA(mc_rows=2, mc_cols=2, cgra_rows=2, cgra_cols=2)
    mc.getCgraParam(0, 0).tile_at(0, 1).fuDict["fdiv"] = 0

    vec_arch = build_vector_cgra_arch_dict(mc, config_mem_size=16)
    yaml_path = dump_yaml(vec_arch, tmp_path / "vector_arch.yaml")

    parser = ArchParser(str(yaml_path))
    assert parser.cgra_rows == 2
    assert parser.cgra_columns == 2
    assert parser.per_cgra_rows == 2
    assert parser.per_cgra_columns == 2
    parsed = parser.parse_multi_cgra_param()
    assert parsed is not None
