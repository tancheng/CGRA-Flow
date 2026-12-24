"""Unit and real-compiler integration tests for common/neura_compiler.py."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from common.arch_yaml import build_neura_arch_dict, dump_yaml
from common.cgra_param_tile import ParamTile
from common.neura_compiler import (
    NeuraCompiler,
    NeuraCompilerError,
    NeuraToolchain,
    direction_to_delta,
    parse_instructions_yaml_to_schedule,
    parse_kernels_from_llvm_ir,
    parse_mapping_info_from_mlir,
    parse_neura_dfg_mlir,
    summarize_tool_errors,
    write_dfg_dot,
)


# ---------------------------------------------------------------------------
# Unit tests (no external binaries required)
# ---------------------------------------------------------------------------


def test_summarize_tool_errors_keeps_only_mlir_diagnostics():
    stderr = "\n".join(
        [
            "[ctrl2data] Processing neura.return operation...",
            '  %0 = "neura.constant"() <{value = 0 : i32}> : () -> !neura.data<i32, i1>',
            "/jobs/x/spmv/kernel.mlir:9:3: error: minimum II 35 (rec_mii = 5, res_mii = 35) exceeds the "
            "32 control memory items (ctrl_mem_items) of the architecture",
            "[MapToAcceleratorPass] Failed to map function.",
        ]
    )
    assert summarize_tool_errors(stderr) == (
        "minimum II 35 (rec_mii = 5, res_mii = 35) exceeds the 32 control memory items "
        "(ctrl_mem_items) of the architecture"
    )


def test_summarize_tool_errors_deduplicates_and_falls_back_to_tail():
    repeated = "k.mlir:1:1: error: operation neura.div is not supported by any tile\n" * 2
    assert summarize_tool_errors(repeated) == "operation neura.div is not supported by any tile"
    assert summarize_tool_errors("x" * 2000 + "crashed", tail_chars=7) == "crashed"
    assert summarize_tool_errors("tool crashed", "pass output") == "tool crashed"
    assert summarize_tool_errors("/jobs/x/my kernel.mlir:9:3: error: no mapping found") == "no mapping found"
    assert summarize_tool_errors("<unknown>:0: error: bad input") == "bad input"


def test_summarize_tool_errors_ignores_error_text_inside_printed_ir():
    stdout = '  neura.return {note = "error: misleading"} : () -> ()\n'
    assert summarize_tool_errors("", stdout) == stdout.strip()


def test_parse_kernels_from_llvm_ir_filters_main_and_intrinsics():
    sample_ir = """
    define dso_local noundef i32 @main() {
      ret i32 0
    }
    define dso_local void @_Z6kernelPfS_S_(ptr %0, ptr %1, ptr %2) {
      ret void
    }
    define internal i32 @"helper_fn"(i32 %a) {
      ret i32 %a
    }
    declare void @llvm.dbg.value(metadata)
    define void @llvm.fake.intrinsic() {
      ret void
    }
    """
    assert parse_kernels_from_llvm_ir(sample_ir) == ["_Z6kernelPfS_S_", "helper_fn"]


def test_parse_mapping_info_from_mlir():
    mlir = """
    func.func @_Z6kernelPfS_S_() attributes {
      accelerator = "neura",
      mapping_info = {compiled_ii = 5 : i32, mapping_mode = "spatial-temporal", mapping_strategy = "heuristic", rec_mii = 5 : i32, res_mii = 2 : i32, x_tiles = 4 : i32, y_tiles = 4 : i32}
    } {
      neura.yield
    }
    """
    info = parse_mapping_info_from_mlir(mlir)
    assert info == {
        "compiled_ii": 5,
        "rec_mii": 5,
        "res_mii": 2,
        "x_tiles": 4,
        "y_tiles": 4,
        "mapping_mode": "spatial-temporal",
        "mapping_strategy": "heuristic",
    }


def test_parse_neura_dfg_mlir_extracts_nodes_edges_and_recurrence_mii(tmp_path: Path):
    sample_dfg_mlir = """
    func.func @kernel() {
      %0 = "neura.grant_once"() <{constant_value = 0 : i64}> : () -> !neura.data<i64, i1>
      %1 = neura.reserve : !neura.data<i64, i1>
      %2 = neura.phi_start %0, %1 : !neura.data<i64, i1>, !neura.data<i64, i1> -> !neura.data<i64, i1>
      %3 = "neura.add"(%2) {rhs_value = 1 : i64} : (!neura.data<i64, i1>) -> !neura.data<i64, i1>
      %4 = "neura.icmp"(%3) <{cmpType = "eq"}> {rhs_value = 32 : i64} : (!neura.data<i64, i1>) -> !neura.data<i1, i1>
      %5 = "neura.not"(%4) : (!neura.data<i1, i1>) -> !neura.data<i1, i1>
      %6 = neura.grant_predicate %3, %5 : !neura.data<i64, i1>, !neura.data<i1, i1> -> !neura.data<i64, i1>
      neura.ctrl_mov %6 -> %1 : !neura.data<i64, i1> !neura.data<i64, i1>
      neura.return_void %4 : !neura.data<i1, i1>
      neura.yield
    }
    """
    nodes, edges, rec_mii = parse_neura_dfg_mlir(sample_dfg_mlir)
    # 7 non-reserve/non-ctrl_mov ops: grant_once, phi_start, add, icmp, not, grant_predicate, return_void
    assert len(nodes) == 7
    assert len(edges) >= 7
    # Longest recurrence cycle: phi_start -> add -> icmp -> not -> grant_predicate -> phi_start (length 5)
    assert rec_mii == 5

    dot_path = write_dfg_dot(nodes, edges, tmp_path / "dfg.dot")
    dot_text = dot_path.read_text(encoding="utf-8")
    assert "digraph DFG" in dot_text
    assert "PHI_START" in dot_text
    assert "->" in dot_text


def test_parse_instructions_yaml_to_schedule():
    yaml_data = {
        "array_config": {
            "columns": 4,
            "rows": 4,
            "compiled_ii": 5,
            "cores": [
                {
                    "column": 1,
                    "row": 0,
                    "core_id": "1",
                    "entries": [
                        {
                            "entry_id": "entry0",
                            "instructions": [
                                {
                                    "index_per_ii": 3,
                                    "operations": [
                                        {
                                            "opcode": "LOAD",
                                            "id": 24,
                                            "time_step": 3,
                                            "invalid_iterations": 0,
                                            "src_operands": [{"operand": "NORTH", "color": "RED"}],
                                            "dst_operands": [{"operand": "EAST", "color": "RED"}],
                                        }
                                    ],
                                }
                            ],
                        }
                    ],
                },
                {
                    "column": 2,
                    "row": 0,
                    "core_id": "2",
                    "entries": [
                        {
                            "entry_id": "entry0",
                            "instructions": [
                                {
                                    "index_per_ii": 4,
                                    "operations": [
                                        {
                                            "opcode": "DATA_MOV",
                                            "id": 300,
                                            "time_step": 4,
                                            "invalid_iterations": 0,
                                            "src_operands": [{"operand": "WEST", "color": "RED"}],
                                            "dst_operands": [{"operand": "NORTH", "color": "RED"}],
                                        }
                                    ],
                                }
                            ],
                        }
                    ],
                },
            ],
        }
    }
    sched = parse_instructions_yaml_to_schedule(yaml_data)
    assert sched["compiled_ii"] == 5
    assert sched["tiles"]["1"]["3"] == ["LOAD#24"]
    assert sched["tiles"]["2"]["4"] == ["DATA_MOV#300"]
    # Tile 1 (1,0) -> EAST -> Tile 2 (2,0) at cycle 3
    assert sched["links"]["1"]["2"] == [3]
    # Tile 2 (2,0) -> NORTH -> Tile 6 (2,1) at cycle 4
    assert sched["links"]["2"]["6"] == [4]


def test_multi_hop_link_ports_in_link_schedule():
    assert direction_to_delta("X2Y0") == (2, 0)
    assert direction_to_delta("x-2y1") == (-2, 1)
    assert direction_to_delta("NORTHEAST") == (1, 1)
    assert direction_to_delta("$3") is None

    op = {
        "opcode": "DATA_MOV",
        "id": 7,
        "time_step": 2,
        "invalid_iterations": 0,
        "src_operands": [{"operand": "X-2Y0", "color": "RED"}],
        "dst_operands": [{"operand": "X2Y0", "color": "RED"}],
    }
    yaml_data = {
        "array_config": {
            "columns": 3,
            "rows": 3,
            "compiled_ii": 3,
            "cores": [
                {
                    "column": 0,
                    "row": 1,
                    "core_id": "3",
                    "entries": [{"entry_id": "entry0", "instructions": [
                        {"index_per_ii": 2, "operations": [op]}]}],
                }
            ],
        }
    }
    sched = parse_instructions_yaml_to_schedule(yaml_data)
    # Tile 3 (0,1) -> X2Y0 -> Tile 5 (2,1) at cycle 2
    assert sched["links"]["3"]["5"] == [2]


# ---------------------------------------------------------------------------
# Real compiler integration tests (require built mlir-neura-opt + LLVM 20)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def neura_compiler() -> NeuraCompiler:
    try:
        toolchain = NeuraToolchain.discover(repo_root=REPO_ROOT)
    except NeuraCompilerError as exc:
        pytest.skip(f"Neura toolchain not built/available: {exc}")
    return NeuraCompiler(toolchain)


class _SimpleCgraModel:
    def __init__(self, rows: int = 4, columns: int = 4, config_mem_size: int = 20):
        self.rows = rows
        self.columns = columns
        self.configMemSize = config_mem_size
        self.tiles = [
            ParamTile(y * columns + x, x, y, x * 110, y * 110, 70, 70)
            for y in range(rows)
            for x in range(columns)
        ]
        self.templateLinks = []


def test_real_neura_compile_dfg_and_map_fir_cpp(neura_compiler: NeuraCompiler, tmp_path: Path):
    """Compiles and maps CGRA-Flow/fir.cpp end-to-end using dataflow (Neura)."""
    cgra = _SimpleCgraModel(rows=4, columns=4, config_mem_size=20)
    arch_yaml = dump_yaml(build_neura_arch_dict(cgra), tmp_path / "neura_arch.yaml")

    compiled = neura_compiler.compile_source(REPO_ROOT / "fir.cpp", tmp_path)
    assert any("kernel" in k for k in compiled.kernels), f"Unexpected kernels: {compiled.kernels}"
    kernel_name = next(k for k in compiled.kernels if "kernel" in k)

    mlir_path = neura_compiler.extract_kernel_to_mlir(compiled.ir_path, kernel_name, tmp_path)
    assert mlir_path.is_file()

    dfg = neura_compiler.generate_dfg(mlir_path, tmp_path, kernel_name=kernel_name, valid_tile_count=16)
    assert dfg.node_count > 0
    assert dfg.edge_count > 0
    assert dfg.rec_mii >= 1
    assert dfg.res_mii >= 1
    assert dfg.dot_path.is_file()
    if neura_compiler.toolchain.dot is not None:
        assert dfg.png_path is not None and dfg.png_path.is_file()

    result = neura_compiler.map_kernel(mlir_path, arch_yaml, tmp_path, kernel_name=kernel_name)
    assert result.success, f"Mapping failed: {result.error_message}"
    assert result.compiled_ii > 0
    assert result.rec_mii > 0
    assert result.res_mii > 0
    assert result.x_tiles == 4 and result.y_tiles == 4
    assert result.dfg_node_count > 0
    assert result.speedup > 0
    assert result.instructions_yaml_path is not None and result.instructions_yaml_path.is_file()
    assert result.instructions_asm_path is not None and result.instructions_asm_path.is_file()
    assert result.dfg_dot_path is not None and result.dfg_dot_path.is_file()
    assert len(result.schedule["tiles"]) > 0
    assert len(result.schedule["links"]) > 0


def test_real_neura_honors_disabled_tiles(neura_compiler: NeuraCompiler, tmp_path: Path):
    """Verifies disabled tiles exported by CGRA-Flow are never used by Neura mapping."""
    cgra = _SimpleCgraModel(rows=4, columns=4, config_mem_size=20)
    # Disable tiles (1, 1) and (0, 1) (IDs 5 and 4)
    for t in cgra.tiles:
        if (t.dimX, t.dimY) in {(1, 1), (0, 1)}:
            t.disabled = True
    arch_yaml = dump_yaml(build_neura_arch_dict(cgra), tmp_path / "disabled_tiles_arch.yaml")

    fir_int = REPO_ROOT / "dataflow" / "test" / "benchmark" / "CGRA-Bench" / "kernels" / "fir" / "fir_int.cpp"
    if not fir_int.is_file():
        pytest.skip("dataflow CGRA-Bench submodule not initialized")

    result = neura_compiler.compile_and_map(fir_int, arch_yaml, tmp_path, kernel_name="kernel")
    assert result.success, f"Mapping with disabled tiles failed: {result.error_message}"
    assert "4" not in result.schedule["tiles"]
    assert "5" not in result.schedule["tiles"]
    mapped_mlir = result.mapped_mlir_path.read_text(encoding="utf-8")
    assert "x = 1 : i32, y = 1 : i32" not in mapped_mlir
    assert "x = 0 : i32, y = 1 : i32" not in mapped_mlir


def test_real_neura_honors_ctrl_mem_limit(neura_compiler: NeuraCompiler, tmp_path: Path):
    """Verifies impossible ctrl_mem_items (< RecMII) fails gracefully instead of crashing."""
    cgra = _SimpleCgraModel(rows=4, columns=4, config_mem_size=2)
    arch_yaml = dump_yaml(build_neura_arch_dict(cgra), tmp_path / "tiny_ctrl_mem.yaml")

    result = neura_compiler.compile_and_map(REPO_ROOT / "fir.cpp", arch_yaml, tmp_path, kernel_name="kernel")
    assert not result.success


@pytest.mark.parametrize(
    "rel_source,extra_flags",
    [
        ("dataflow/test/benchmark/CGRA-Bench/kernels/fir/fir_int.cpp", []),
        ("dataflow/test/benchmark/axpy/axpy_int.cpp", ["-std=c++17"]),
        ("dataflow/test/benchmark/CGRA-Bench/kernels/relu/relu_int.cpp", []),
        ("dataflow/test/benchmark/CGRA-Bench/kernels/histogram/histogram_int.cpp", []),
    ],
)
def test_real_neura_multiple_kernels(
    neura_compiler: NeuraCompiler, tmp_path: Path, rel_source: str, extra_flags: list[str]
):
    """Compiles and maps multiple representative benchmark kernels via NeuraCompiler."""
    src = REPO_ROOT / rel_source
    if not src.is_file():
        pytest.skip(f"Benchmark source not available: {src}")

    cgra = _SimpleCgraModel(rows=4, columns=4, config_mem_size=20)
    arch_yaml = dump_yaml(build_neura_arch_dict(cgra), tmp_path / "arch.yaml")

    result = neura_compiler.compile_and_map(
        src,
        arch_yaml,
        tmp_path,
        kernel_name="kernel",
        extra_clang_flags=extra_flags,
        render_dfg_png=False,
    )
    assert result.success, f"Failed on {rel_source}: {result.error_message}"
    assert result.compiled_ii > 0
    assert result.schedule["tiles"]


def test_real_neura_exhaustive_backtrack_mode(neura_compiler: NeuraCompiler, tmp_path: Path):
    """Verifies exhaustive backtrack mode works when selected by the UI."""
    cgra = _SimpleCgraModel(rows=4, columns=4, config_mem_size=20)
    arch_yaml = dump_yaml(build_neura_arch_dict(cgra), tmp_path / "arch.yaml")

    result = neura_compiler.compile_and_map(
        REPO_ROOT / "fir.cpp",
        arch_yaml,
        tmp_path,
        kernel_name="kernel",
        backtrack_config="exhaustive",
        render_dfg_png=False,
    )
    assert result.success, f"Exhaustive mapping failed: {result.error_message}"
    assert result.backtrack_config == "exhaustive"
    assert result.compiled_ii > 0
