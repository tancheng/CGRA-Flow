"""End to end: Neura maps a kernel, VectorCGRA RTL runs it, and the result must
match the C golden.

This is the check that catches a submodule bump (dataflow or VectorCGRA) that
breaks the flow as a whole while each repo's own tests stay green. It is slow
(an RTL build and simulation per kernel), so it runs only when
CGRA_FLOW_RTL_E2E=1, in its own CI job.

Architectures:
- mesh: the default 4x4 mesh.
- multi_hop: a 4x4 mesh whose columns 1 and 2 are joined only by multi-hop links
  (x,y)<->(x+2,y), built through the Web UI export, so the mapping must use
  X<dx>Y<dy> ports and RTL runs on CgraTemplateRTL with port maps.
- ring_multi_hop: the same cut and multi-hop links on a ring. VectorCGRA builds the ring
  as a mesh (Neura's ring is a subset of it), so RTL must not pick a king mesh.
- multi_hop_tile_off: like multi_hop, with tile (3,3) disabled. The multi-hop link to it is left
  out and RTL is built without the tile.
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

pytestmark = pytest.mark.skipif(
    os.environ.get("CGRA_FLOW_RTL_E2E") != "1",
    reason="set CGRA_FLOW_RTL_E2E=1 to run the Neura + VectorCGRA RTL end-to-end tests",
)

ARCHS = os.environ.get("CGRA_FLOW_RTL_E2E_ARCHS", "mesh,multi_hop,ring_multi_hop,multi_hop_tile_off").split(",")
KERNELS = os.environ.get("CGRA_FLOW_RTL_E2E_KERNELS", "fir,gemv").split(",")
MULTI_HOP_PORT = re.compile(r"^X-?\d+Y-?\d+$")


def _arch(kind: str) -> dict:
    def pe(x: int, y: int) -> dict:
        return {"peId": f"pe-{x}-{y}", "direction": "link"}

    connections = []
    if kind in ("multi_hop", "ring_multi_hop", "multi_hop_tile_off"):
        for y in range(4):
            connections.append({"source": pe(1, y), "destination": pe(2, y), "bidirectional": True, "disabled": True})
            for x in range(2):
                connections.append({"source": pe(x, y), "destination": pe(x + 2, y), "bidirectional": True})
    off = {(3, 3)} if kind == "multi_hop_tile_off" else set()
    return {
        "architecture": {
            "CGRAs": [{
                "x": 0, "y": 0, "perCgraRows": 4, "perCgraColumns": 4,
                "intraTopology": "Ring" if kind == "ring_multi_hop" else "Mesh",
                "PEs": [dict({"id": f"pe-{x}-{y}", "x": x, "y": y}, **({"disabled": True} if (x, y) in off else {}))
                        for y in range(4) for x in range(4)],
            }],
            "PEConnections": connections,
        }
    }


def _operands(instructions_yaml: Path) -> set[str]:
    config = yaml.safe_load(instructions_yaml.read_text())["array_config"]
    return {
        str(o["operand"]).upper()
        for core in config["cores"]
        for entry in core["entries"]
        for inst in entry["instructions"]
        for op in inst["operations"]
        for o in op.get("src_operands", []) + op.get("dst_operands", [])
    }


@pytest.fixture(scope="module")
def compiler():
    from common.neura_compiler import NeuraCompiler, NeuraToolchain

    return NeuraCompiler(NeuraToolchain.discover(repo_root=ROOT))


@pytest.fixture(scope="module")
def rtl_cache(tmp_path_factory) -> Path:
    # One Verilator build cache for the module: kernels on the same fabric
    # share the build.
    return tmp_path_factory.mktemp("vcgra_cache")


@pytest.mark.parametrize("kernel", KERNELS)
@pytest.mark.parametrize("arch_kind", ARCHS)
def test_neura_mapping_matches_c_golden_on_vectorcgra_rtl(arch_kind, kernel, compiler, rtl_cache, tmp_path):
    from common.arch_yaml import dump_yaml
    from common.kernel_runner import (
        compare_against_golden,
        infer_kernel_spec,
        patch_neura_yaml,
        run_c_golden,
        run_vectorcgra_rtl_simulation,
    )
    from web_ui.portal_backend import BENCHMARK_SOURCES, _arch_data_bitwidth, portal_arch_to_neura_yaml

    arch_yaml = tmp_path / "architecture.yaml"
    dump_yaml(portal_arch_to_neura_yaml(_arch(arch_kind)), arch_yaml)

    src = next((ROOT / r for r in BENCHMARK_SOURCES[kernel] if (ROOT / r).is_file()), None)
    assert src is not None, f"benchmark source for {kernel} not found (is dataflow's CGRA-Bench checked out?)"
    comp = compiler.compile_source(src, tmp_path)
    name = comp.kernels[0]
    mlir = compiler.extract_kernel_to_mlir(comp.ir_path, name, tmp_path)
    mapping = compiler.map_kernel(mlir, arch_yaml, tmp_path, kernel_name=name, strategy="heuristic",
                                  render_dfg_png=False)
    assert mapping.success, f"Neura mapping failed: {mapping.error_message}"

    multi_hop_ports = {o for o in _operands(mapping.instructions_yaml_path) if MULTI_HOP_PORT.match(o)}
    if arch_kind != "mesh":
        # Columns 1 and 2 are only joined by multi-hop links, so the mapping must use them.
        assert multi_hop_ports, "the mapping on the multi-hop fabric uses no multi-hop port"
    else:
        assert not multi_hop_ports

    spec = infer_kernel_spec(src, comp.ir_path, name)
    patched = tmp_path / "patched.yaml"
    patch_neura_yaml(spec, mapping.instructions_yaml_path, patched)
    golden = run_c_golden(src, spec, tmp_path / "golden")
    # The datapath width the UI generates hardware with.
    data_bitwidth = _arch_data_bitwidth(_arch(arch_kind))
    rtl = run_vectorcgra_rtl_simulation(
        patched, spec, tmp_path / "vcgra", ROOT, max_cycles=4000, timeout_seconds=3600,
        backend=os.environ.get("CGRA_FLOW_RTL_E2E_BACKEND", "auto"), cache_dir=rtl_cache, arch_yaml=arch_yaml,
        data_bitwidth=data_bitwidth,
    )
    if arch_kind != "mesh":
        # RTL is built from the same fabric the design exporter generates.
        fabric = yaml.safe_load((tmp_path / "vcgra" / "vcgra_arch.yaml").read_text())
        assert fabric["cgra_defaults"]["base_topology"] == "mesh"
        absent = {(t["tile_x"], t["tile_y"]) for t in fabric.get("tile_overrides", []) if not t["existence"]}
        assert absent == ({(3, 3)} if arch_kind == "multi_hop_tile_off" else set())
    result = compare_against_golden(spec, golden, rtl, data_bitwidth=data_bitwidth)
    mismatches = [(a["name"], m) for a in result["arrays"] for m in a["mismatches"][:5]]
    print(f"[{arch_kind}/{kernel}] II={mapping.compiled_ii} multi-hop ports={sorted(multi_hop_ports)} "
          f"width={data_bitwidth} backend={rtl.get('backend')} cycles={rtl.get('cycles')} passed={result['passed']}")
    assert result["passed"], (
        f"{kernel} on {arch_kind}: RTL does not match the C golden "
        f"(cycles={rtl.get('cycles')}, mismatches={mismatches}, return={result['return']})"
    )
