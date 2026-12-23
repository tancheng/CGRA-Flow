"""Generates the SystemVerilog of a Portal UI architecture with VectorCGRA.

This is the one implementation of "Generate SVerilog": the local web UI
backend calls `generate_sverilog`, and the cgra-flow-ui runner runs this module
from the command line, so both produce the RTL of the design the user drew.

Command line::

    python -m common.sverilog_gen --arch-json project.json --out DIR \
        [--vectorcgra-parent DIR] [--single-cgra-only]

`--arch-json` holds the Portal project data (``{"architecture": {...}}``).
On success the last line of stdout is a JSON summary; on failure the reason is
printed to stderr and the exit code is 1.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from common.arch_yaml import dump_yaml
from common.portal_arch import portal_arch_to_vector_cgra_yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
SUPPORTED_DATA_BITWIDTHS = (8, 16, 32)


class SverilogGenerationError(RuntimeError):
    """Raised when the architecture is invalid or the translation fails."""

    def __init__(self, message: str, stdout: str = "", stderr: str = ""):
        super().__init__(message)
        self.stdout = stdout
        self.stderr = stderr


@dataclass
class SverilogResult:
    out_dir: Path
    arch_yaml: Path
    # Single-CGRA top copied to design.v, the input of synthesis and layout.
    design: Optional[Path]
    # Multi-CGRA top first (if any), then the single-CGRA top.
    verilog_files: list[Path] = field(default_factory=list)
    stdout: str = ""


_PY_EXCEPTION_RE = re.compile(r"^(?:[\w.]+\.)?(\w*(?:Error|Exception)): (.+)$", re.MULTILINE)


def _failure_reason(stderr: str, stdout: str) -> str:
    """Returns the last Python exception line, or the tail of the output."""
    text = stderr or stdout
    matches = _PY_EXCEPTION_RE.findall(text)
    if matches:
        name, message = matches[-1]
        return f"{name}: {message.strip()}"
    return text.strip()[-1500:] or "SVerilog generation failed"


def validate_vector_cgra_arch(arch_dict: dict[str, Any]) -> None:
    """Rejects designs VectorCGRA cannot elaborate, with the reason."""
    mc_def = arch_dict.get("multi_cgra_defaults") or {}
    data_nbits = int((mc_def.get("memory") or {}).get("data bitwidth", 16))
    if data_nbits not in SUPPORTED_DATA_BITWIDTHS:
        raise SverilogGenerationError(
            f"Unsupported dataBitwidth = {data_nbits}. Supported values are 8, 16, or 32."
        )
    mc_rows = int(mc_def.get("rows", 1))
    mc_cols = int(mc_def.get("columns", 1))
    if mc_rows > mc_cols:
        raise SverilogGenerationError(
            f"VectorCGRA requires Multi-CGRA rows <= columns (got {mc_rows}x{mc_cols}). "
            f"Please use {mc_cols}x{mc_rows} instead."
        )


def _translation_script(
    arch_path: Path, vectorcgra_parent: Path, data_nbits: int, num_cgras: int, single_cgra_only: bool
) -> str:
    return f"""
import os, sys
sys.path.insert(0, {str(vectorcgra_parent)!r})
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
if {0 if single_cgra_only else num_cgras} >= 2:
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


def generate_sverilog(
    arch_wrapper: dict[str, Any],
    out_dir: Path,
    *,
    vectorcgra_parent: Optional[Path] = None,
    python: str = sys.executable,
    single_cgra_only: bool = False,
    timeout: Optional[float] = None,
) -> SverilogResult:
    """Translates the architecture to SystemVerilog in `out_dir`.

    `vectorcgra_parent` is the directory that contains the `VectorCGRA`
    package (the CGRA-Flow checkout by default). `single_cgra_only` skips the
    multi-CGRA top, which needs far more memory to elaborate.
    """
    # The translator runs inside `out_dir`, so relative paths must be resolved here.
    out_dir = Path(out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    arch_dict = portal_arch_to_vector_cgra_yaml(arch_wrapper)
    validate_vector_cgra_arch(arch_dict)
    # Once the design is valid, drops RTL an earlier run left here, so the
    # result lists only this design's files.
    for pattern in ("design.v", "CgraTemplateRTL__*.v", "MeshMultiCgraTemplateRTL__*.v"):
        for stale in out_dir.glob(pattern):
            stale.unlink()
    arch_path = out_dir / "arch.yaml"
    dump_yaml(arch_dict, arch_path)

    mc_def = arch_dict["multi_cgra_defaults"]
    data_nbits = int(mc_def["memory"]["data bitwidth"])
    num_cgras = int(mc_def.get("rows", 1)) * int(mc_def.get("columns", 1))
    script = _translation_script(
        arch_path, Path(vectorcgra_parent or REPO_ROOT).resolve(), data_nbits, num_cgras, single_cgra_only
    )
    try:
        proc = subprocess.run(
            [python, "-c", script],
            cwd=str(out_dir),
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise SverilogGenerationError(f"SVerilog generation timed out after {exc.timeout:.0f}s") from exc
    if proc.returncode != 0:
        raise SverilogGenerationError(_failure_reason(proc.stderr, proc.stdout), proc.stdout, proc.stderr)

    cgra_v_files = sorted(out_dir.glob("CgraTemplateRTL__*.v"))
    design = None
    if cgra_v_files:
        design = out_dir / "design.v"
        shutil.copy2(cgra_v_files[0], design)
    multi_v_files = sorted(out_dir.glob("MeshMultiCgraTemplateRTL__*.v"))
    candidates = (multi_v_files + cgra_v_files) or sorted(
        p for p in out_dir.glob("*.v") if p.name != "design.v"
    )
    return SverilogResult(
        out_dir=out_dir,
        arch_yaml=arch_path,
        design=design,
        verilog_files=candidates[:2],
        stdout=proc.stdout,
    )


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--arch-json", required=True, type=Path, help="Portal project data JSON")
    parser.add_argument("--out", required=True, type=Path, help="Output directory")
    parser.add_argument("--vectorcgra-parent", type=Path, default=None)
    parser.add_argument("--single-cgra-only", action="store_true")
    parser.add_argument("--timeout", type=float, default=None)
    args = parser.parse_args(argv)

    arch_wrapper = json.loads(args.arch_json.read_text(encoding="utf-8"))
    try:
        result = generate_sverilog(
            arch_wrapper,
            args.out,
            vectorcgra_parent=args.vectorcgra_parent,
            single_cgra_only=args.single_cgra_only,
            timeout=args.timeout,
        )
    except SverilogGenerationError as exc:
        sys.stdout.write(exc.stdout)
        sys.stderr.write(exc.stderr)
        print(f"error: {exc}", file=sys.stderr)
        return 1
    sys.stdout.write(result.stdout)
    print(
        json.dumps(
            {
                "arch_yaml": str(result.arch_yaml),
                "design": str(result.design) if result.design else None,
                "verilog_files": [str(p) for p in result.verilog_files],
            }
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
