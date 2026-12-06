"""Headless unit tests for common/cgra_param.py and common/cgra_multi_param.py."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from common.cgra_multi_param import MultiCGRAParam
from common.cgra_param import CGRAParam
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


def _make_mesh_cgra(rows: int = 3, cols: int = 3) -> CGRAParam:
    cgra = CGRAParam(rows, cols)
    spm = ParamSPM(50, rows, rows)
    cgra.initDataSPM(spm)

    for y in range(rows):
        for x in range(cols):
            tid = y * cols + x
            cgra.addTile(ParamTile(tid, x, y, x * 110, y * 110, 70, 70))

    for y in range(rows):
        for x in range(cols):
            src = cgra.getTileOfDim(x, y)
            if x + 1 < cols:
                dst = cgra.getTileOfDim(x + 1, y)
                cgra.addTemplateLink(ParamLink(src, dst, PORT_EAST, PORT_WEST))
                cgra.addTemplateLink(ParamLink(dst, src, PORT_WEST, PORT_EAST))
            if y + 1 < rows:
                dst = cgra.getTileOfDim(x, y + 1)
                cgra.addTemplateLink(ParamLink(src, dst, PORT_NORTH, PORT_SOUTH))
                cgra.addTemplateLink(ParamLink(dst, src, PORT_SOUTH, PORT_NORTH))
        left = cgra.getTileOfDim(0, y)
        cgra.addTemplateLink(ParamLink(spm, left, y, PORT_WEST))
        cgra.addTemplateLink(ParamLink(left, spm, PORT_WEST, y))

    cgra.updatedLinks = cgra.templateLinks[:]
    return cgra


def test_cgra_param_reset_links_does_not_raise_attribute_error():
    """Regression test for legacy `s.xbarPort2Type` AttributeError in resetLinks()."""
    cgra = _make_mesh_cgra(2, 2)
    disabled_ports: list[str] = []

    cgra.set_cgra_param_callbacks(
        switchDataSPMOutLinks=lambda: None,
        updateFunCheckoutButtons=lambda *_args: None,
        updateFunCheckVars=lambda *_args: None,
        updateXbarCheckbuttons=lambda xbar_type, state: disabled_ports.append(xbar_type)
        if state == "disabled"
        else None,
        updateXbarCheckVars=lambda *_args: None,
        getFunCheckVars=lambda: {},
        getXbarCheckVars=lambda: {},
    )
    cgra.resetTiles()
    cgra.resetLinks()
    assert len(disabled_ports) > 0


def test_cgra_param_headless_reset_without_callbacks():
    cgra = _make_mesh_cgra(2, 2)
    cgra.tiles[0].disabled = True
    cgra.resetTiles()
    cgra.resetLinks()
    assert all(not t.disabled for t in cgra.tiles)
    assert len(cgra.updatedLinks) == len(cgra.templateLinks)


def test_cgra_param_update_links_fuses_through_disabled_middle_tile():
    cgra = _make_mesh_cgra(1, 3)
    middle = cgra.getTileOfDim(1, 0)
    middle.disabled = True
    cgra.updateLinks()

    left = cgra.getTileOfDim(0, 0)
    right = cgra.getTileOfDim(2, 0)
    fused_lr = cgra.getUpdatedLink(left, right)
    fused_rl = cgra.getUpdatedLink(right, left)
    assert fused_lr is not None
    assert fused_rl is not None


def test_cgra_param_validation_messages():
    cgra = _make_mesh_cgra(2, 2)
    assert cgra.getErrorMessage() == ""

    # Removing all FUs on tile 0 must report an error.
    for fu in fuTypeList:
        cgra.tiles[0].fuDict[fu] = 0
    assert "Tile 0" in cgra.getErrorMessage()

    # Disabling all tiles must report at least one tile needed.
    for t in cgra.tiles:
        t.disabled = True
    assert "At least one tile" in cgra.getErrorMessage()


def test_multi_cgra_selected_id_non_square_grid():
    """Regression test: 2x3 Multi-CGRA IDs must use `row * cols + col` (unique 0..5)."""
    mc = MultiCGRAParam(rows=2, cols=3)
    seen_ids: list[int] = []
    for r in range(2):
        for c in range(3):
            mc.setSelectedCgra(r, c)
            seen_ids.append(mc.getSelectedCgraId())
    assert seen_ids == [0, 1, 2, 3, 4, 5]

    with pytest.raises(IndexError):
        mc.setSelectedCgra(2, 0)
