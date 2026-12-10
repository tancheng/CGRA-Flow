"""Unit tests for refactored UI modules (ui/*) and launch.py."""

from __future__ import annotations

import os
import py_compile
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import launch
from common.cgra_param import CGRAParam
from common.cgra_param_link import ParamLink
from common.cgra_param_tile import ParamTile
from common.constants import PORT_EAST, PORT_NORTH, PORT_SOUTH, PORT_WEST
from ui.runners import parse_cacti_output, parse_yosys_area, prepare_openroad_files
from ui.schedule_renderer import apply_schedule_to_cgra
from ui.theme import DARK_PALETTE, LIGHT_PALETTE, get_theme_palette
from ui.widgets import schedule_ui_call, set_entry_value


def test_theme_palette_selection():
    assert get_theme_palette("dark") == DARK_PALETTE
    assert get_theme_palette(None) == DARK_PALETTE
    assert get_theme_palette("light") == LIGHT_PALETTE
    assert get_theme_palette("LIGHT") == LIGHT_PALETTE


def test_set_entry_value_and_schedule_ui_call():
    class _FakeEntry:
        def __init__(self):
            self.value = "old"

        def delete(self, _start, _end):
            self.value = ""

        def insert(self, _index, text):
            self.value = text

    class _FakeMaster:
        def __init__(self):
            self.scheduled = []

        def after(self, delay, fn):
            self.scheduled.append((delay, fn))
            fn()

    entry = _FakeEntry()
    master = _FakeMaster()
    schedule_ui_call(master, set_entry_value, entry, 42)
    assert entry.value == "42"
    assert len(master.scheduled) == 1 and master.scheduled[0][0] == 0


def test_apply_schedule_to_cgra_clears_stale_and_handles_missing_ids():
    cgra = CGRAParam(2, 2)
    for y in range(2):
        for x in range(2):
            cgra.addTile(ParamTile(y * 2 + x, x, y, x * 110, y * 110, 70, 70))
    t0, t1 = cgra.getTileOfID(0), cgra.getTileOfID(1)
    lk = ParamLink(t0, t1, PORT_EAST, PORT_WEST)
    cgra.addTemplateLink(lk)
    cgra.updatedLinks = [lk]

    # Seed stale schedule entries.
    t0.mapping[99] = "STALE"
    lk.mapping.add(99)

    schedule = {
        "tiles": {"0": {"1": ["ADD#33"]}, "999": {"0": ["IGNORED"]}},
        "links": {"0": {"1": [1, 2], "999": [0]}},
    }
    tile_slots, link_slots = apply_schedule_to_cgra(cgra, schedule)
    assert tile_slots == 1
    assert link_slots == 2
    assert t0.mapping == {1: "ADD#33"}
    assert lk.mapping == {1, 2}


def test_parse_cacti_and_yosys_outputs():
    cacti_sample = """
    Power Components:
      Data array: Total dynamic read energy/access  (nJ): 0.05
      Data side (with Output driver) (ns): 2.0
      Data array: Area (mm2): 0.123
    """
    res = parse_cacti_output(cacti_sample)
    assert res is not None
    assert abs(res.spm_power_mw - 25.0) < 1e-6
    assert abs(res.spm_area_mm2 - 0.123) < 1e-6
    assert parse_cacti_output("invalid output") is None

    yosys_sample = "   Chip area for top module '\\CgraTemplateRTL': 125000.0\n"
    area = parse_yosys_area(yosys_sample)
    assert area is not None and abs(area - 0.125) < 1e-9
    assert parse_yosys_area("no area here") is None


def test_prepare_openroad_files_preserves_newlines_and_cwd(tmp_path: Path):
    """Regression test: module header rewrite must keep newline and never mutate os.getcwd()."""
    cwd_before = os.getcwd()
    v_dir = tmp_path / "build" / "verilog"
    v_dir.mkdir(parents=True)
    (v_dir / "design.v").write_text(
        "module CgraTemplateRTL__abc123 (\n  input logic clk\n);\nendmodule\n",
        encoding="utf-8",
    )

    sdc = tmp_path / "constraint.sdc"
    sdc.write_text("create_clock -period 10 [get_ports clk]\n", encoding="utf-8")
    cfg = tmp_path / "config.mk"
    cfg.write_text("export PLATFORM = sky130hd\nexport DESIGN_NAME = CgraTemplateRTL\n", encoding="utf-8")
    orfs_dir = tmp_path / "orfs_flow"

    dst_cfg = prepare_openroad_files(
        tmp_path,
        platform_name="asap7",
        constraint_file=sdc,
        config_file=cfg,
        verilog_dir=v_dir,
        orfs_flow_dir=orfs_dir,
        run_sv2v=False,
    )

    assert os.getcwd() == cwd_before
    copied_v = (orfs_dir / "designs" / "src" / "CgraTemplateRTL" / "CgraTemplateRTL.v").read_text(
        encoding="utf-8"
    )
    assert copied_v.startswith("module CgraTemplateRTL (\n  input logic clk\n")
    cfg_lines = dst_cfg.read_text(encoding="utf-8").splitlines()
    assert cfg_lines[0] == "export PLATFORM         = asap7"
    assert cfg_lines[1] == "export DESIGN_NAME = CgraTemplateRTL"


def test_launch_build_command_modes(tmp_path: Path):
    cmd_dark, cwd = launch.build_launch_command(0, tmp_path)
    assert cmd_dark[1].endswith("mode_dark_light.py")
    assert "--theme" not in cmd_dark
    assert cwd == tmp_path / "build"

    cmd_light, _ = launch.build_launch_command(1, tmp_path)
    assert cmd_light[-2:] == ["--theme", "light"]

    cmd_classic, _ = launch.build_launch_command(2, tmp_path)
    assert cmd_classic[1].endswith("mode_classic.py")


def test_all_python_entry_files_compile_cleanly():
    py_files = [
        REPO_ROOT / "launch.py",
        REPO_ROOT / "mode_dark_light.py",
        REPO_ROOT / "mode_classic.py",
        REPO_ROOT / "mode_dark_light_single_cgra.py",
        *sorted((REPO_ROOT / "common").glob("*.py")),
        *sorted((REPO_ROOT / "ui").glob("*.py")),
    ]
    for path in py_files:
        py_compile.compile(str(path), doraise=True)
