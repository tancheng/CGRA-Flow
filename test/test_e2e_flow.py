"""Full End-to-End (E2E) integration tests for CGRA-Flow with Neura (dataflow).

Exercises the complete CGRA-Flow pipeline without GUI interaction:
  1. Architecture modeling -> VectorCGRA `arch.yaml` + Neura `neura_arch.yaml`
  2. VectorCGRA `ArchParser` validation of the exported `arch.yaml`
  3. Live `dataflow` (`mlir-neura-opt`) compilation, DFG extraction, and mapping
  4. Live `Zeonica` functional simulation verifying numerical correctness (-40)
     directly on the YAML instructions emitted by CGRA-Flow's `NeuraCompiler`
  5. Verification that legacy `CGRA-Mapper` / `llvm-12` dependencies are removed
"""

from __future__ import annotations

import os
import shutil
import subprocess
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
from common.constants import PORT_EAST, PORT_NORTH, PORT_SOUTH, PORT_WEST
from common.neura_compiler import NeuraCompiler, NeuraCompilerError, NeuraToolchain


class _HeadlessCgra:
    def __init__(self, rows: int = 4, columns: int = 4, config_mem_size: int = 20):
        self.rows = rows
        self.columns = columns
        self.configMemSize = config_mem_size
        self.dataMemSize = 4
        self.tiles = [
            ParamTile(y * columns + x, x, y, x * 110, y * 110, 70, 70)
            for y in range(rows)
            for x in range(columns)
        ]
        self.templateLinks: list[ParamLink] = []
        self.dataSPM = ParamSPM(50, rows, rows)
        by_xy = {(t.dimX, t.dimY): t for t in self.tiles}
        for y in range(rows):
            for x in range(columns):
                src = by_xy[(x, y)]
                if x + 1 < columns:
                    dst = by_xy[(x + 1, y)]
                    self.templateLinks.append(ParamLink(src, dst, PORT_EAST, PORT_WEST))
                    self.templateLinks.append(ParamLink(dst, src, PORT_WEST, PORT_EAST))
                if y + 1 < rows:
                    dst = by_xy[(x, y + 1)]
                    self.templateLinks.append(ParamLink(src, dst, PORT_NORTH, PORT_SOUTH))
                    self.templateLinks.append(ParamLink(dst, src, PORT_SOUTH, PORT_NORTH))


class _HeadlessMultiCgra:
    def __init__(self, mc_rows: int = 1, mc_cols: int = 1, cgra_rows: int = 4, cgra_cols: int = 4):
        self.rows = mc_rows
        self.cols = mc_cols
        self.cgras = [
            [_HeadlessCgra(cgra_rows, cgra_cols) for _ in range(mc_cols)]
            for _ in range(mc_rows)
        ]

    def getCgraParam(self, row: int, col: int) -> _HeadlessCgra:
        return self.cgras[row][col]


@pytest.fixture(scope="module")
def neura_compiler() -> NeuraCompiler:
    try:
        toolchain = NeuraToolchain.discover(repo_root=REPO_ROOT)
    except NeuraCompilerError as exc:
        pytest.skip(f"Neura toolchain not available: {exc}")
    return NeuraCompiler(toolchain)


def test_cgra_mapper_completely_removed():
    """Ensures CGRA-Mapper submodule and LLVM-12/libmapperPass references are gone."""
    assert not (REPO_ROOT / "CGRA-Mapper").exists()
    gitmodules = (REPO_ROOT / ".gitmodules").read_text(encoding="utf-8")
    assert "CGRA-Mapper" not in gitmodules

    checked_files = [
        REPO_ROOT / "web_ui" / "portal_backend.py",
        REPO_ROOT / "web_ui" / "server.py",
        REPO_ROOT / "common" / "tool_runners.py",
        REPO_ROOT / "docker" / "Dockerfile",
        REPO_ROOT / ".github" / "workflows" / "main.yml",
    ]
    forbidden = ("libmapperPass.so", "CGRA-Mapper", "clang-12", "opt-12", "llvm-dis-12")
    for path in checked_files:
        content = path.read_text(encoding="utf-8")
        for token in forbidden:
            assert token not in content, f"Found legacy token '{token}' in {path}"


def test_e2e_cgra_flow_arch_to_neura_to_zeonica_simulation(
    neura_compiler: NeuraCompiler, tmp_path: Path
):
    """Full closed-loop E2E: CGRA-Flow arch -> VectorCGRA ArchParser -> Neura compile/map -> Zeonica sim."""
    fir_int = (
        REPO_ROOT
        / "dataflow"
        / "test"
        / "benchmark"
        / "CGRA-Bench"
        / "kernels"
        / "fir"
        / "fir_int.cpp"
    )
    if not fir_int.is_file():
        pytest.skip("dataflow CGRA-Bench submodule not initialized")

    # 1. Build architecture from CGRA-Flow model and export VectorCGRA arch.yaml.
    mc = _HeadlessMultiCgra(mc_rows=1, mc_cols=1, cgra_rows=4, cgra_cols=4)
    vec_arch_path = dump_yaml(
        build_vector_cgra_arch_dict(mc, topology="mesh", config_mem_size=20),
        tmp_path / "arch.yaml",
    )

    # 2. Verify VectorCGRA ArchParser parses the exact same arch.yaml (when pymtl3 is installed).
    try:
        from VectorCGRA.multi_cgra.arch_parser.ArchParser import ArchParser

        parser = ArchParser(str(vec_arch_path))
        assert parser.per_cgra_rows == 4
        assert parser.per_cgra_columns == 4
        assert parser.parse_multi_cgra_param() is not None
    except ImportError:
        pass

    # 3. Convert VectorCGRA arch.yaml -> Neura arch YAML and compile/map fir_int.cpp.
    neura_arch_dict = convert_vector_cgra_to_neura_arch(load_yaml(vec_arch_path))
    neura_arch_path = dump_yaml(neura_arch_dict, tmp_path / "neura_arch.yaml")

    result = neura_compiler.compile_and_map(
        fir_int,
        neura_arch_path,
        tmp_path / "kernel",
        kernel_name="kernel",
        render_dfg_png=True,
    )
    assert result.success, f"Neura mapping failed: {result.error_message}"
    assert result.compiled_ii > 0
    assert result.instructions_yaml_path is not None and result.instructions_yaml_path.is_file()
    assert result.instructions_asm_path is not None and result.instructions_asm_path.is_file()
    assert result.schedule["tiles"]

    # 4. Run Zeonica functional simulation on the freshly generated instructions YAML
    #    and verify exact numerical output (FIR dot product == -40).
    go_bin = shutil.which("go")
    if go_bin is None or not (REPO_ROOT / "zeonica" / "go.mod").is_file():
        pytest.skip("Go toolchain or zeonica submodule not available")

    env = dict(os.environ)
    env["ZEONICA_PROGRAM_YAML"] = str(result.instructions_yaml_path)
    proc = subprocess.run(
        [go_bin, "test", "-v", "-run", "TestFirFromNeuraCompiler", "."],
        cwd=str(REPO_ROOT / "test" / "zeonica_e2e"),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, (
        f"Zeonica functional simulation failed (rc={proc.returncode}):\n"
        f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    )
    assert "got=-40 expected=-40" in proc.stdout


def test_e2e_cgra_flow_fir_cpp_with_custom_disabled_tile(
    neura_compiler: NeuraCompiler, tmp_path: Path
):
    """End-to-end test of CGRA-Flow's bundled fir.cpp on a customized CGRA with disabled tiles."""
    cgra = _HeadlessCgra(rows=4, columns=4, config_mem_size=20)
    # Disable tile (3, 3) -> tile ID 15
    cgra.tiles[15].disabled = True
    neura_arch_path = dump_yaml(build_neura_arch_dict(cgra), tmp_path / "custom_arch.yaml")

    compiled = neura_compiler.compile_source(REPO_ROOT / "fir.cpp", tmp_path / "kernel")
    kernel_name = next(k for k in compiled.kernels if "kernel" in k)
    mlir_path = neura_compiler.extract_kernel_to_mlir(
        compiled.ir_path, kernel_name, tmp_path / "kernel"
    )
    dfg = neura_compiler.generate_dfg(
        mlir_path, tmp_path / "kernel", kernel_name=kernel_name, valid_tile_count=15
    )
    assert dfg.node_count > 0
    assert dfg.dot_path.is_file()

    result = neura_compiler.map_kernel(
        mlir_path, neura_arch_path, tmp_path / "kernel", kernel_name=kernel_name
    )
    assert result.success, f"Custom-arch FIR mapping failed: {result.error_message}"
    assert "15" not in result.schedule["tiles"]
    assert result.compiled_ii > 0
