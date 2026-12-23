"""Tests for common/sverilog_gen.py, the shared "Generate SVerilog" step."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from common.sverilog_gen import (  # noqa: E402
    SverilogGenerationError,
    _failure_reason,
    generate_sverilog,
    main,
)


def _arch(data_bitwidth: int = 16, multi_rows: int = 1, multi_cols: int = 1, config_mem: int = 16) -> dict:
    """A 2x2 integer CGRA, the Portal UI default design."""
    fus = {
        "add": True, "mul": True, "div": True, "shift": True, "logic": True, "cmp": True,
        "sel": True, "phi": True, "loop_control": True, "constant": True, "mem": True,
        "mem_indexed": True, "return": True, "grant": True, "alloca": True, "type_conv": True,
        "fadd": False, "fmul": False, "fdiv": False, "fmul_fadd": False, "fadd_fadd": False,
        "vfmul": False,
    }
    pes = [{"id": f"pe-{x}-{y}", "x": x, "y": y, "tileFunctionalUnits": dict(fus)} for y in range(2) for x in range(2)]
    return {
        "architecture": {
            "multiCgraRows": multi_rows,
            "multiCgraColumns": multi_cols,
            "dataBitwidth": data_bitwidth,
            "CGRAs": [
                {"x": 0, "y": 0, "perCgraRows": 2, "perCgraColumns": 2, "configMemoryEntries": config_mem, "PEs": pes}
            ],
        }
    }


def test_rejects_unsupported_data_bitwidth_and_keeps_previous_rtl(tmp_path: Path):
    previous = tmp_path / "design.v"
    previous.write_text("module CgraTemplateRTL; endmodule\n", encoding="utf-8")
    with pytest.raises(SverilogGenerationError, match="Unsupported dataBitwidth = 64"):
        generate_sverilog(_arch(data_bitwidth=64), tmp_path)
    assert previous.is_file()


def test_rejects_more_multi_cgra_rows_than_columns(tmp_path: Path):
    with pytest.raises(SverilogGenerationError, match="rows <= columns"):
        generate_sverilog(_arch(multi_rows=2, multi_cols=1), tmp_path)


def test_failure_reason_is_the_last_python_exception():
    stderr = "\n".join(
        [
            "Traceback (most recent call last):",
            '  File "<string>", line 40, in <module>',
            "pymtl3.dsl.errors.InvalidConnectionError: first",
            "During handling of the above exception, another exception occurred:",
            "ValueError: Unsupported floating-point payload width 64",
        ]
    )
    assert _failure_reason(stderr, "") == "ValueError: Unsupported floating-point payload width 64"
    assert _failure_reason("", "plain tail") == "plain tail"


def test_cli_reports_the_reason_and_fails(tmp_path: Path, capsys):
    arch_json = tmp_path / "project.json"
    arch_json.write_text(json.dumps(_arch(data_bitwidth=64)), encoding="utf-8")
    assert main(["--arch-json", str(arch_json), "--out", str(tmp_path / "out")]) == 1
    assert "error: Unsupported dataBitwidth = 64" in capsys.readouterr().err


@pytest.mark.skipif(
    importlib.util.find_spec("pymtl3") is None or not (REPO_ROOT / "VectorCGRA" / "cgra").is_dir(),
    reason="needs pymtl3 and the VectorCGRA submodule",
)
def test_generates_the_users_single_cgra(tmp_path: Path):
    result = generate_sverilog(_arch(config_mem=32), tmp_path)
    assert result.design is not None and result.design.is_file()
    text = result.design.read_text(encoding="utf-8")
    # The design follows the architecture: a 16-bit data path and no FP units.
    assert "module CgraTemplateRTL" in text
    assert "FpAddRTL" not in text
    assert [p.name for p in result.verilog_files][0].startswith("CgraTemplateRTL__")


@pytest.mark.skipif(
    importlib.util.find_spec("pymtl3") is None or not (REPO_ROOT / "VectorCGRA" / "cgra").is_dir(),
    reason="needs pymtl3 and the VectorCGRA submodule",
)
def test_cli_accepts_a_relative_output_dir_and_drops_stale_rtl(tmp_path: Path, monkeypatch, capsys):
    arch_json = tmp_path / "project.json"
    arch_json.write_text(json.dumps(_arch()), encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    out = Path("rtl")
    out.mkdir()
    stale = out / "MeshMultiCgraTemplateRTL__stale.v"
    stale.write_text("module stale; endmodule\n", encoding="utf-8")
    assert main(["--arch-json", str(arch_json), "--out", "rtl", "--vectorcgra-parent", str(REPO_ROOT)]) == 0
    summary = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert not stale.exists()
    assert all(Path(f).name.startswith("CgraTemplateRTL__") for f in summary["verilog_files"])
    assert (tmp_path / "rtl" / "design.v").is_file()
