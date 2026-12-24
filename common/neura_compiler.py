"""Neura (`dataflow`) compiler backend for CGRA-Flow.

Encapsulates the full compilation, DFG extraction, CGRA mapping, and code
generation pipeline powered by LLVM 20 + `mlir-neura-opt`:

  C/C++ source
    -> clang / clang++ (-S -emit-llvm -O3 -fno-vectorize -fno-unroll-loops)
    -> llvm-extract (--func=<kernel>)
    -> mlir-translate (--import-llvm)
    -> mlir-neura-opt (Neura lowering -> DFG / Mapping -> Code Generation)
    -> tmp-generated-dfg.{dot,yaml}, tmp-generated-instructions.{yaml,asm}

All operations run with explicit working directories and never mutate `os.getcwd()`.
"""

from __future__ import annotations

import math
import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence, Union

import yaml

# Directional operand names emitted by `GenerateCodePass` mapped to (dx, dy)
# in CGRA-Flow / Neura Cartesian tile coordinates (x right, y up).
DIRECTION_TO_DELTA: dict[str, tuple[int, int]] = {
    "NORTH": (0, 1),
    "SOUTH": (0, -1),
    "EAST": (1, 0),
    "WEST": (-1, 0),
    "NORTHEAST": (1, 1),
    "NORTHWEST": (-1, 1),
    "SOUTHEAST": (1, -1),
    "SOUTHWEST": (-1, -1),
}

# Ports for links between non-adjacent tiles are named `X<dx>Y<dy>`
# (e.g. `X2Y0`), matching `Architecture::getPortName` in Neura.
_MULTI_HOP_PORT_RE = re.compile(r"^X(-?\d+)Y(-?\d+)$")


def direction_to_delta(name: str) -> Optional[tuple[int, int]]:
    """Return (dx, dy) for a directional operand name, or None."""
    upper = name.upper()
    if upper in DIRECTION_TO_DELTA:
        return DIRECTION_TO_DELTA[upper]
    match = _MULTI_HOP_PORT_RE.match(upper)
    if match:
        return int(match.group(1)), int(match.group(2))
    return None

NEURA_DFG_PASSES: tuple[str, ...] = (
    "--assign-accelerator",
    "--lower-llvm-to-neura",
    "--promote-input-arg-to-const",
    "--fold-constant",
    "--canonicalize-return",
    "--canonicalize-live-in",
    "--leverage-predicated-value",
    "--transform-ctrl-to-data-flow",
    "--fold-constant",
)


class NeuraCompilerError(RuntimeError):
    """Raised when a Neura compilation, DFG extraction, or mapping step fails."""



# A diagnostic line is `<file>:<line>[:<col>]: error: <message>` or a bare `error: <message>`;
# anchoring at the line start skips `error: ` inside printed IR attributes.
_MLIR_ERROR_RE = re.compile(r"^(?:.+?:\d+(?::\d+)?: )?error: (.+)$", re.MULTILINE)


def summarize_tool_errors(stderr: str, stdout: str = "", tail_chars: int = 1500) -> str:
    """Returns the reason a Neura tool failed.

    The MLIR diagnostics (``<loc>: error: <message>``) state why mapping
    failed, e.g. that the minimum II exceeds the control memory items or that
    no tile has a needed function unit. They sit among tens of kilobytes of
    pass debug output, so only those lines are kept. Falls back to the tail of
    the output when the tool emitted no diagnostic.
    """
    text = "\n".join(part for part in (stderr, stdout) if part)
    messages: list[str] = []
    for match in _MLIR_ERROR_RE.finditer(text):
        message = match.group(1).strip()
        if message and message not in messages:
            messages.append(message)
    if messages:
        return "\n".join(messages)
    # Without a diagnostic, stderr (where tools report failures) beats stdout.
    return (stderr.strip() or stdout.strip())[-tail_chars:]

@dataclass(frozen=True)
class NeuraToolchain:
    """Resolved paths to LLVM 20, Neura (`dataflow`), and Graphviz binaries."""

    clang: Path
    clangxx: Path
    llvm_extract: Path
    mlir_translate: Path
    mlir_neura_opt: Path
    dot: Optional[Path] = None

    @classmethod
    def discover(
        cls,
        *,
        repo_root: Optional[Union[str, Path]] = None,
        llvm_bin_dir: Optional[Union[str, Path]] = None,
        dataflow_build_dir: Optional[Union[str, Path]] = None,
    ) -> "NeuraToolchain":
        """Auto-discovers toolchain binaries from explicit arguments, env vars, or defaults."""
        root = Path(repo_root).resolve() if repo_root else Path(__file__).resolve().parent.parent

        llvm_candidates: list[Path] = []
        if llvm_bin_dir:
            llvm_candidates.append(Path(llvm_bin_dir))
        for env_var in ("LLVM_BIN_DIR", "LLVM_DIR_ROOT", "LLVM_BUILD_DIR"):
            val = os.environ.get(env_var)
            if val:
                p = Path(val)
                llvm_candidates.append(p / "bin" if (p / "bin").is_dir() else p)
        llvm_candidates.extend(
            [
                root / "llvm-project" / "bin",
                root.parent / "llvm-project" / "bin",
                Path("/WORK_REPO/llvm-project/bin"),
                Path.home() / "llvm-project" / "bin",
            ]
        )

        def _find_llvm_tool(name: str) -> Path:
            for directory in llvm_candidates:
                candidate = directory / name
                if candidate.is_file() and os.access(candidate, os.X_OK):
                    return candidate
            found = shutil.which(name)
            if found:
                return Path(found)
            raise NeuraCompilerError(
                f"Required LLVM 20 tool '{name}' not found. "
                "Set LLVM_BIN_DIR or LLVM_DIR_ROOT, or add llvm-project/bin to PATH."
            )

        neura_candidates: list[Path] = []
        env_neura = os.environ.get("NEURA_OPT_BIN")
        if env_neura:
            neura_candidates.append(Path(env_neura))
        if dataflow_build_dir:
            neura_candidates.append(
                Path(dataflow_build_dir) / "tools" / "mlir-neura-opt" / "mlir-neura-opt"
            )
        neura_candidates.extend(
            [
                root / "dataflow" / "build" / "tools" / "mlir-neura-opt" / "mlir-neura-opt",
                Path("/WORK_REPO/CGRA-Flow/dataflow/build/tools/mlir-neura-opt/mlir-neura-opt"),
            ]
        )

        mlir_neura_opt: Optional[Path] = None
        for candidate in neura_candidates:
            if candidate.is_file() and os.access(candidate, os.X_OK):
                mlir_neura_opt = candidate
                break
        if mlir_neura_opt is None:
            found = shutil.which("mlir-neura-opt")
            if found:
                mlir_neura_opt = Path(found)
        if mlir_neura_opt is None:
            raise NeuraCompilerError(
                "Required Neura compiler binary 'mlir-neura-opt' not found. "
                "Build dataflow via ./tools/build_dataflow.sh or set NEURA_OPT_BIN."
            )

        dot_bin = shutil.which("dot")
        return cls(
            clang=_find_llvm_tool("clang"),
            clangxx=_find_llvm_tool("clang++"),
            llvm_extract=_find_llvm_tool("llvm-extract"),
            mlir_translate=_find_llvm_tool("mlir-translate"),
            mlir_neura_opt=mlir_neura_opt,
            dot=Path(dot_bin) if dot_bin else None,
        )


@dataclass
class CompiledIR:
    """Result of compiling a C/C++ source file to LLVM IR."""

    source_path: Path
    ir_path: Path
    kernels: list[str]


@dataclass
class DFGResult:
    """Result of lowering a kernel to a Neura Data-Flow Graph (pre-mapping)."""

    kernel_name: str
    dfg_mlir_path: Path
    dot_path: Path
    png_path: Optional[Path]
    node_count: int
    edge_count: int
    rec_mii: int
    res_mii: int


@dataclass
class MappingResult:
    """Result of mapping a kernel onto a CGRA architecture via Neura (`dataflow`)."""

    success: bool
    kernel_name: str
    compiled_ii: int = -1
    rec_mii: int = 0
    res_mii: int = 0
    dfg_node_count: int = 0
    x_tiles: int = 0
    y_tiles: int = 0
    mapping_strategy: str = "heuristic"
    backtrack_config: str = "heuristic"
    mapped_mlir_path: Optional[Path] = None
    instructions_yaml_path: Optional[Path] = None
    instructions_asm_path: Optional[Path] = None
    dfg_dot_path: Optional[Path] = None
    dfg_yaml_path: Optional[Path] = None
    dfg_png_path: Optional[Path] = None
    schedule: dict[str, Any] = field(default_factory=dict)
    stdout: str = ""
    stderr: str = ""
    error_message: str = ""

    @property
    def speedup(self) -> float:
        if self.compiled_ii <= 0 or self.dfg_node_count <= 0:
            return 0.0
        return round(self.dfg_node_count / self.compiled_ii, 2)


# ---------------------------------------------------------------------------
# Pure parsing & graph analysis helpers (unit-testable without binaries)
# ---------------------------------------------------------------------------

_LLVM_DEFINE_RE = re.compile(
    r'^\s*define\b[^@]*@(?:"([^"]+)"|([^\s(]+))\s*\(', re.MULTILINE
)


def parse_kernels_from_llvm_ir(ir_text: str) -> list[str]:
    """Extracts candidate kernel function names defined in LLVM IR (excluding `main`)."""
    kernels: list[str] = []
    seen: set[str] = set()
    for match in _LLVM_DEFINE_RE.finditer(ir_text):
        name = match.group(1) or match.group(2)
        if not name or name in seen:
            continue
        if name == "main" or name.startswith("llvm."):
            continue
        seen.add(name)
        kernels.append(name)
    return kernels


def parse_mapping_info_from_mlir(mlir_text: str) -> dict[str, Any]:
    """Parses the `mapping_info = { ... }` attribute dictionary from mapped Neura MLIR."""
    info: dict[str, Any] = {}
    block_match = re.search(r"mapping_info\s*=\s*\{([^}]*)\}", mlir_text)
    if not block_match:
        return info

    body = block_match.group(1)
    for int_key in ("compiled_ii", "rec_mii", "res_mii", "x_tiles", "y_tiles"):
        m = re.search(rf"\b{int_key}\s*=\s*(-?\d+)", body)
        if m:
            info[int_key] = int(m.group(1))
    for str_key in ("mapping_mode", "mapping_strategy", "backtrack_config"):
        m = re.search(rf'\b{str_key}\s*=\s*"([^"]+)"', body)
        if m:
            info[str_key] = m.group(1)
    return info


_SSA_ASSIGN_OP_RE = re.compile(
    r'^\s*(%[A-Za-z0-9_]+)\s*=\s*(?:"(neura\.[A-Za-z0-9_]+)"|(neura\.[A-Za-z0-9_]+))(.*)$'
)
_VOID_OP_RE = re.compile(
    r'^\s*(?:"(neura\.[A-Za-z0-9_]+)"|(neura\.[A-Za-z0-9_]+))(.*)$'
)
_SSA_REF_RE = re.compile(r"(%[A-Za-z0-9_]+)")


def _compute_max_simple_cycle_length(
    node_ids: Sequence[int], edges: Sequence[tuple[int, int]], max_nodes_for_exact: int = 256
) -> int:
    """Computes the longest elementary cycle length (RecMII) in a directed DFG.

    Uses DFS over strongly connected components; for graphs without cycles
    returns 0.
    """
    adj: dict[int, list[int]] = {n: [] for n in node_ids}
    for u, v in edges:
        if u in adj and v in adj:
            adj[u].append(v)

    # Tarjan's SCC algorithm to isolate cyclic components.
    index = 0
    indices: dict[int, int] = {}
    lowlink: dict[int, int] = {}
    stack: list[int] = []
    on_stack: set[int] = set()
    sccs: list[list[int]] = []

    def strongconnect(v: int) -> None:
        nonlocal index
        indices[v] = index
        lowlink[v] = index
        index += 1
        stack.append(v)
        on_stack.add(v)
        for w in adj.get(v, ()):
            if w not in indices:
                strongconnect(w)
                lowlink[v] = min(lowlink[v], lowlink[w])
            elif w in on_stack:
                lowlink[v] = min(lowlink[v], indices[w])
        if lowlink[v] == indices[v]:
            comp: list[int] = []
            while True:
                w = stack.pop()
                on_stack.remove(w)
                comp.append(w)
                if w == v:
                    break
            sccs.append(comp)

    for n in node_ids:
        if n not in indices:
            strongconnect(n)

    max_cycle = 0
    for comp in sccs:
        comp_set = set(comp)
        if len(comp) == 1:
            u = comp[0]
            if u in adj.get(u, ()):
                max_cycle = max(max_cycle, 1)
            continue

        if len(comp) > max_nodes_for_exact:
            max_cycle = max(max_cycle, len(comp))
            continue

        # Bounded DFS for longest elementary cycle inside this SCC.
        ordered = sorted(comp)
        for start in ordered:
            visited: set[int] = {start}

            def dfs(curr: int, depth: int) -> None:
                nonlocal max_cycle
                for nxt in adj[curr]:
                    if nxt not in comp_set or nxt < start:
                        continue
                    if nxt == start:
                        if depth > max_cycle:
                            max_cycle = depth
                    elif nxt not in visited:
                        visited.add(nxt)
                        dfs(nxt, depth + 1)
                        visited.remove(nxt)

            dfs(start, 1)

    return max_cycle


def parse_neura_dfg_mlir(mlir_text: str) -> tuple[list[dict[str, Any]], list[tuple[int, int]], int]:
    """Parses lowered Neura dataflow MLIR into DFG nodes, edges, and RecMII estimate."""
    nodes: list[dict[str, Any]] = []
    ssa_to_node: dict[str, int] = {}
    reserve_ssas: set[str] = set()
    raw_ops: list[tuple[Optional[str], str, str]] = []

    for raw_line in mlir_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("//") or line.startswith("neura.yield"):
            continue
        m_assign = _SSA_ASSIGN_OP_RE.match(line)
        if m_assign:
            ssa = m_assign.group(1)
            op = m_assign.group(2) or m_assign.group(3)
            rest = m_assign.group(4)
            if op == "neura.reserve":
                reserve_ssas.add(ssa)
            else:
                node_id = len(nodes)
                short_op = op.replace("neura.", "").upper()
                nodes.append({"id": node_id, "ssa": ssa, "opcode": short_op, "op": op})
                ssa_to_node[ssa] = node_id
            raw_ops.append((ssa, op, rest))
            continue

        m_void = _VOID_OP_RE.match(line)
        if m_void:
            op = m_void.group(1) or m_void.group(2)
            rest = m_void.group(3)
            if op == "neura.ctrl_mov":
                raw_ops.append((None, op, rest))
            elif op not in ("neura.yield",):
                node_id = len(nodes)
                short_op = op.replace("neura.", "").upper()
                nodes.append({"id": node_id, "ssa": None, "opcode": short_op, "op": op})
                raw_ops.append((f"__void_{node_id}", op, rest))
                ssa_to_node[f"__void_{node_id}"] = node_id

    # Map each `neura.reserve` SSA token to the `neura.phi_start` consumer(s) that read it.
    reserve_consumers: dict[str, list[int]] = {r: [] for r in reserve_ssas}
    edge_set: set[tuple[int, int]] = set()

    for ssa, op, rest in raw_ops:
        if op == "neura.reserve":
            continue
        # Strip trailing type signature after ':' so type params aren't scanned as SSA operands.
        operand_part = rest.split(":", 1)[0]
        # Strip attribute dictionaries `{...}` and `<{...}>`.
        operand_part = re.sub(r"<\{[^}]*\}>", "", operand_part)
        operand_part = re.sub(r"\{[^}]*\}", "", operand_part)

        if op == "neura.ctrl_mov":
            # Format: `neura.ctrl_mov %val -> %reserve : ...`
            if "->" in operand_part:
                lhs, rhs = operand_part.split("->", 1)
                src_refs = _SSA_REF_RE.findall(lhs)
                dst_refs = _SSA_REF_RE.findall(rhs)
                for src_ref in src_refs:
                    src_id = ssa_to_node.get(src_ref)
                    if src_id is None:
                        continue
                    for dst_ref in dst_refs:
                        if dst_ref in reserve_consumers:
                            # Resolved in second pass once all phi_start consumers are collected.
                            pass
                        elif dst_ref in ssa_to_node:
                            edge_set.add((src_id, ssa_to_node[dst_ref]))
            continue

        dst_id = ssa_to_node.get(ssa) if ssa else None
        if dst_id is None:
            continue
        for ref in _SSA_REF_RE.findall(operand_part):
            if ref in reserve_consumers:
                reserve_consumers[ref].append(dst_id)
            elif ref in ssa_to_node and ssa_to_node[ref] != dst_id:
                edge_set.add((ssa_to_node[ref], dst_id))

    # Connect `neura.ctrl_mov %src -> %reserve` back-edges to each consumer of `%reserve`.
    for _, op, rest in raw_ops:
        if op != "neura.ctrl_mov":
            continue
        operand_part = rest.split(":", 1)[0]
        if "->" not in operand_part:
            continue
        lhs, rhs = operand_part.split("->", 1)
        for src_ref in _SSA_REF_RE.findall(lhs):
            src_id = ssa_to_node.get(src_ref)
            if src_id is None:
                continue
            for dst_ref in _SSA_REF_RE.findall(rhs):
                for consumer_id in reserve_consumers.get(dst_ref, ()):
                    edge_set.add((src_id, consumer_id))

    edges = sorted(edge_set)
    rec_mii = _compute_max_simple_cycle_length([n["id"] for n in nodes], edges)
    return nodes, edges, rec_mii


def write_dfg_dot(
    nodes: Sequence[Mapping[str, Any]],
    edges: Sequence[tuple[int, int]],
    dot_path: Union[str, Path],
) -> Path:
    """Writes a Graphviz DOT file for a pre-mapping Neura DFG."""
    path = Path(dot_path)
    path.parent.mkdir(parents=True, exist_ok=True)

    def _color(opcode: str) -> str:
        if opcode in ("LOAD", "STORE", "LOAD_INDEXED", "STORE_INDEXED", "GEP"):
            return "lightyellow"
        if opcode in ("CONSTANT", "GRANT_ONCE", "GRANT_PREDICATE", "GRANT_ALWAYS"):
            return "lightblue"
        if opcode in ("PHI", "PHI_START"):
            return "lavender"
        if opcode in ("RETURN", "RETURN_VALUE", "RETURN_VOID"):
            return "mistyrose"
        return "white"

    lines = [
        "digraph DFG {",
        "  rankdir=TB;",
        "  node [shape=box, style=filled];",
    ]
    for node in nodes:
        nid = node["id"]
        opcode = node["opcode"]
        lines.append(
            f'  n{nid} [label="{opcode}\\nID={nid}", fillcolor={_color(opcode)}];'
        )
    for src, dst in edges:
        lines.append(f"  n{src} -> n{dst};")
    lines.append("}")

    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def parse_instructions_yaml_to_schedule(
    yaml_data: Mapping[str, Any],
    *,
    rows: Optional[int] = None,
    cols: Optional[int] = None,
) -> dict[str, Any]:
    """Converts `tmp-generated-instructions.yaml` into a UI-ready schedule dictionary.

    Returns:
        {
            "rows": int,
            "columns": int,
            "compiled_ii": int,
            "tiles": { "<tile_id>": { "<cycle>": ["<OPCODE>#<id>", ...] } },
            "links": { "<src_tile_id>": { "<dst_tile_id>": [cycle, ...] } },
            "operations": [ {tile_id, x, y, cycle, opcode, id, time_step, ...}, ... ],
        }
    """
    array_cfg = yaml_data.get("array_config") or {}
    resolved_cols = int(cols if cols is not None else array_cfg.get("columns", 0))
    resolved_rows = int(rows if rows is not None else array_cfg.get("rows", 0))
    compiled_ii = int(array_cfg.get("compiled_ii", 0))

    tiles_schedule: dict[str, dict[str, list[str]]] = {}
    links_sets: dict[tuple[int, int], set[int]] = {}
    operations: list[dict[str, Any]] = []

    for core in array_cfg.get("cores") or []:
        col = int(core.get("column", 0))
        row = int(core.get("row", 0))
        if "core_id" in core and str(core["core_id"]).isdigit():
            tile_id = int(core["core_id"])
        else:
            tile_id = row * resolved_cols + col

        str_tile = str(tile_id)
        for entry in core.get("entries") or []:
            for inst in entry.get("instructions") or []:
                cycle = int(inst.get("index_per_ii", 0))
                str_cycle = str(cycle)
                for op in inst.get("operations") or []:
                    opcode = str(op.get("opcode", "OP"))
                    op_id = op.get("id")
                    label = f"{opcode}#{op_id}" if op_id is not None else opcode
                    tiles_schedule.setdefault(str_tile, {}).setdefault(str_cycle, []).append(label)

                    dst_operands = [
                        str(d.get("operand", "")) for d in (op.get("dst_operands") or [])
                    ]
                    src_operands = [
                        str(s.get("operand", "")) for s in (op.get("src_operands") or [])
                    ]

                    operations.append(
                        {
                            "tile_id": tile_id,
                            "x": col,
                            "y": row,
                            "cycle": cycle,
                            "opcode": opcode,
                            "id": op_id,
                            "time_step": op.get("time_step"),
                            "invalid_iterations": op.get("invalid_iterations", 0),
                            "src_operands": src_operands,
                            "dst_operands": dst_operands,
                        }
                    )

                    # Extract inter-tile link transfers from directional dst_operands.
                    for dst_op in dst_operands:
                        delta = direction_to_delta(dst_op)
                        if delta is None:
                            continue
                        nx, ny = col + delta[0], row + delta[1]
                        if 0 <= nx < resolved_cols and 0 <= ny < resolved_rows:
                            dst_tile_id = ny * resolved_cols + nx
                            links_sets.setdefault((tile_id, dst_tile_id), set()).add(cycle)

    links_schedule: dict[str, dict[str, list[int]]] = {}
    for (src_id, dst_id), cycles in sorted(links_sets.items()):
        links_schedule.setdefault(str(src_id), {})[str(dst_id)] = sorted(cycles)

    return {
        "rows": resolved_rows,
        "columns": resolved_cols,
        "compiled_ii": compiled_ii,
        "tiles": tiles_schedule,
        "links": links_schedule,
        "operations": operations,
    }


# ---------------------------------------------------------------------------
# Compiler driver
# ---------------------------------------------------------------------------


class NeuraCompiler:
    """High-level interface to compile, extract DFG, and map kernels with Neura."""

    def __init__(self, toolchain: Optional[NeuraToolchain] = None):
        self.toolchain = toolchain or NeuraToolchain.discover()

    def _run(
        self,
        cmd: Sequence[Union[str, Path]],
        *,
        cwd: Path,
        process_callback: Optional[Callable[[subprocess.Popen], None]] = None,
    ) -> tuple[int, str, str]:
        str_cmd = [str(part) for part in cmd]
        proc = subprocess.Popen(
            str_cmd,
            cwd=str(cwd),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        if process_callback is not None:
            process_callback(proc)
        stdout, stderr = proc.communicate()
        return proc.returncode, stdout, stderr

    def render_dot_to_png(self, dot_path: Path, png_path: Path) -> Optional[Path]:
        """Renders a Graphviz `.dot` file to `.png` if `dot` is available."""
        if self.toolchain.dot is None or not dot_path.is_file():
            return None
        rc, _, _ = self._run(
            [self.toolchain.dot, "-Tpng", dot_path, "-o", png_path],
            cwd=dot_path.parent,
        )
        return png_path if rc == 0 and png_path.is_file() else None

    def compile_source(
        self,
        source_path: Union[str, Path],
        work_dir: Union[str, Path],
        *,
        extra_clang_flags: Optional[Sequence[str]] = None,
    ) -> CompiledIR:
        """Compiles a C/C++ file to LLVM 20 IR (`kernel-full.ll`) and lists kernels."""
        src = Path(source_path).resolve()
        if not src.is_file():
            raise NeuraCompilerError(f"Source file does not exist: {src}")

        out_dir = Path(work_dir).resolve()
        out_dir.mkdir(parents=True, exist_ok=True)
        ir_path = out_dir / "kernel-full.ll"

        is_c = src.suffix.lower() == ".c"
        compiler_bin = self.toolchain.clang if is_c else self.toolchain.clangxx
        cmd: list[Union[str, Path]] = [
            compiler_bin,
            "-S",
            "-emit-llvm",
            "-O3",
            "-fno-vectorize",
            "-fno-unroll-loops",
        ]
        if is_c:
            cmd.append("-std=c11")
        if extra_clang_flags:
            cmd.extend(extra_clang_flags)
        cmd.extend(["-o", ir_path, src])

        rc, stdout, stderr = self._run(cmd, cwd=out_dir)
        if rc != 0 or not ir_path.is_file():
            raise NeuraCompilerError(
                f"Failed to compile {src.name} with {compiler_bin.name} (rc={rc}):\n{stderr or stdout}"
            )

        ir_text = ir_path.read_text(encoding="utf-8", errors="replace")
        kernels = parse_kernels_from_llvm_ir(ir_text)
        return CompiledIR(source_path=src, ir_path=ir_path, kernels=kernels)

    def extract_kernel_to_mlir(
        self,
        ir_path: Union[str, Path],
        kernel_name: str,
        work_dir: Union[str, Path],
    ) -> Path:
        """Extracts a single kernel function from LLVM IR and imports it to MLIR."""
        ir_file = Path(ir_path).resolve()
        out_dir = Path(work_dir).resolve()
        out_dir.mkdir(parents=True, exist_ok=True)

        only_ll = out_dir / "kernel-only.ll"
        mlir_path = out_dir / "kernel.mlir"

        # Prefer exact `--func` extraction, fall back to regex `--rfunc` if needed.
        rc, stdout, stderr = self._run(
            [self.toolchain.llvm_extract, f"--func={kernel_name}", ir_file, "-o", only_ll],
            cwd=out_dir,
        )
        if rc != 0:
            rc, stdout, stderr = self._run(
                [
                    self.toolchain.llvm_extract,
                    f"--rfunc=.*{re.escape(kernel_name)}.*",
                    ir_file,
                    "-o",
                    only_ll,
                ],
                cwd=out_dir,
            )
        if rc != 0 or not only_ll.is_file():
            raise NeuraCompilerError(
                f"llvm-extract failed for kernel '{kernel_name}' (rc={rc}):\n{stderr or stdout}"
            )

        rc, stdout, stderr = self._run(
            [self.toolchain.mlir_translate, "--import-llvm", only_ll, "-o", mlir_path],
            cwd=out_dir,
        )
        if rc != 0 or not mlir_path.is_file():
            raise NeuraCompilerError(
                f"mlir-translate failed for kernel '{kernel_name}' (rc={rc}):\n{stderr or stdout}"
            )

        return mlir_path

    def generate_dfg(
        self,
        mlir_path: Union[str, Path],
        work_dir: Union[str, Path],
        *,
        kernel_name: str = "kernel",
        valid_tile_count: int = 16,
        render_png: bool = True,
    ) -> DFGResult:
        """Lowers MLIR to a Neura DFG, writes `.dot`/`.png`, and estimates RecMII/ResMII."""
        mlir_file = Path(mlir_path).resolve()
        out_dir = Path(work_dir).resolve()
        out_dir.mkdir(parents=True, exist_ok=True)

        dfg_mlir_path = out_dir / "kernel-dfg.mlir"
        cmd: list[Union[str, Path]] = [
            self.toolchain.mlir_neura_opt,
            mlir_file,
            *NEURA_DFG_PASSES,
            "-o",
            dfg_mlir_path,
        ]
        rc, stdout, stderr = self._run(cmd, cwd=out_dir)
        if rc != 0 or not dfg_mlir_path.is_file():
            raise NeuraCompilerError(
                f"mlir-neura-opt DFG lowering failed (rc={rc}):\n{stderr or stdout}"
            )

        dfg_text = dfg_mlir_path.read_text(encoding="utf-8", errors="replace")
        nodes, edges, rec_mii = parse_neura_dfg_mlir(dfg_text)
        node_count = len(nodes)
        tiles = max(int(valid_tile_count), 1)
        res_mii = math.ceil(node_count / tiles) if node_count > 0 else 0

        dot_path = write_dfg_dot(nodes, edges, out_dir / "kernel.dot")
        png_path = (
            self.render_dot_to_png(dot_path, out_dir / "kernel.png") if render_png else None
        )

        return DFGResult(
            kernel_name=kernel_name,
            dfg_mlir_path=dfg_mlir_path,
            dot_path=dot_path,
            png_path=png_path,
            node_count=node_count,
            edge_count=len(edges),
            rec_mii=rec_mii,
            res_mii=res_mii,
        )

    def map_kernel(
        self,
        mlir_path: Union[str, Path],
        arch_yaml_path: Union[str, Path],
        work_dir: Union[str, Path],
        *,
        kernel_name: str = "kernel",
        strategy: str = "heuristic",
        backtrack_config: Optional[str] = None,
        render_dfg_png: bool = True,
        process_callback: Optional[Callable[[subprocess.Popen], None]] = None,
    ) -> MappingResult:
        """Runs full Neura lowering, CGRA mapping, and code generation."""
        mlir_file = Path(mlir_path).resolve()
        arch_file = Path(arch_yaml_path).resolve()
        out_dir = Path(work_dir).resolve()
        out_dir.mkdir(parents=True, exist_ok=True)

        # MapToAcceleratorPass accepts: simple, greedy, exhaustive, customized, or customized=M,D.
        # Treat None / "heuristic" as the pass's default heuristic backtracking ("customized").
        normalized_backtrack = (backtrack_config or "").strip()
        if normalized_backtrack == "heuristic":
            normalized_backtrack = "customized"

        mapped_mlir_path = out_dir / "kernel-mapping.mlir"
        pass_opts = [f"mapping-strategy={strategy}"]
        if normalized_backtrack:
            pass_opts.append(f"backtrack-config={normalized_backtrack}")
        map_pass = f"--map-to-accelerator={' '.join(pass_opts)}"
        resolved_backtrack = normalized_backtrack or "customized"
        cmd: list[Union[str, Path]] = [
            self.toolchain.mlir_neura_opt,
            mlir_file,
            *NEURA_DFG_PASSES,
            "--insert-data-mov",
            map_pass,
            f"--architecture-spec={arch_file}",
            "--generate-code",
            "-o",
            mapped_mlir_path,
        ]

        rc, stdout, stderr = self._run(cmd, cwd=out_dir, process_callback=process_callback)
        if rc != 0 or not mapped_mlir_path.is_file():
            return MappingResult(
                success=False,
                kernel_name=kernel_name,
                mapping_strategy=strategy,
                backtrack_config=resolved_backtrack,
                stdout=stdout,
                stderr=stderr,
                error_message=summarize_tool_errors(stderr, stdout) or f"mlir-neura-opt exited with code {rc}",
            )

        mapped_text = mapped_mlir_path.read_text(encoding="utf-8", errors="replace")
        info = parse_mapping_info_from_mlir(mapped_text)
        compiled_ii = int(info.get("compiled_ii", -1))

        inst_yaml_path = out_dir / "tmp-generated-instructions.yaml"
        inst_asm_path = out_dir / "tmp-generated-instructions.asm"
        dfg_dot_path = out_dir / "tmp-generated-dfg.dot"
        dfg_yaml_path = out_dir / "tmp-generated-dfg.yaml"

        schedule: dict[str, Any] = {}
        if inst_yaml_path.is_file():
            with inst_yaml_path.open("r", encoding="utf-8") as fh:
                inst_yaml_data = yaml.safe_load(fh) or {}
            schedule = parse_instructions_yaml_to_schedule(
                inst_yaml_data,
                rows=info.get("y_tiles"),
                cols=info.get("x_tiles"),
            )
            if compiled_ii <= 0 and schedule.get("compiled_ii", 0) > 0:
                compiled_ii = int(schedule["compiled_ii"])

        dfg_node_count = 0
        if dfg_yaml_path.is_file():
            with dfg_yaml_path.open("r", encoding="utf-8") as fh:
                dfg_yaml_data = yaml.safe_load(fh) or {}
            dfg_node_count = len(dfg_yaml_data.get("nodes") or [])

        dfg_png_path: Optional[Path] = None
        if render_dfg_png and dfg_dot_path.is_file():
            dfg_png_path = self.render_dot_to_png(dfg_dot_path, out_dir / "kernel.png")

        success = compiled_ii > 0 and inst_yaml_path.is_file()
        return MappingResult(
            success=success,
            kernel_name=kernel_name,
            compiled_ii=compiled_ii,
            rec_mii=int(info.get("rec_mii", 0)),
            res_mii=int(info.get("res_mii", 0)),
            dfg_node_count=dfg_node_count,
            x_tiles=int(info.get("x_tiles", schedule.get("columns", 0))),
            y_tiles=int(info.get("y_tiles", schedule.get("rows", 0))),
            mapping_strategy=str(info.get("mapping_strategy", strategy)),
            backtrack_config=resolved_backtrack,
            mapped_mlir_path=mapped_mlir_path,
            instructions_yaml_path=inst_yaml_path if inst_yaml_path.is_file() else None,
            instructions_asm_path=inst_asm_path if inst_asm_path.is_file() else None,
            dfg_dot_path=dfg_dot_path if dfg_dot_path.is_file() else None,
            dfg_yaml_path=dfg_yaml_path if dfg_yaml_path.is_file() else None,
            dfg_png_path=dfg_png_path,
            schedule=schedule,
            stdout=stdout,
            stderr=stderr,
            error_message="" if success else "Neura mapping did not produce a valid II or instructions YAML.",
        )

    def compile_and_map(
        self,
        source_path: Union[str, Path],
        arch_yaml_path: Union[str, Path],
        work_dir: Union[str, Path],
        *,
        kernel_name: Optional[str] = None,
        strategy: str = "heuristic",
        backtrack_config: str = "heuristic",
        extra_clang_flags: Optional[Sequence[str]] = None,
        render_dfg_png: bool = True,
    ) -> MappingResult:
        """Convenience end-to-end helper: C/C++ -> LLVM IR -> MLIR -> Neura Mapping."""
        compiled = self.compile_source(source_path, work_dir, extra_clang_flags=extra_clang_flags)
        if not compiled.kernels:
            raise NeuraCompilerError(f"No kernel functions found in {source_path}")
        selected = kernel_name or compiled.kernels[0]
        if selected not in compiled.kernels:
            # Allow matching substring (e.g. "kernel" matching "_Z6kernelPfS_S_").
            matches = [k for k in compiled.kernels if selected in k]
            if not matches:
                raise NeuraCompilerError(
                    f"Kernel '{selected}' not found in compiled IR. Available: {compiled.kernels}"
                )
            selected = matches[0]
        mlir_path = self.extract_kernel_to_mlir(compiled.ir_path, selected, work_dir)
        return self.map_kernel(
            mlir_path,
            arch_yaml_path,
            work_dir,
            kernel_name=selected,
            strategy=strategy,
            backtrack_config=backtrack_config,
            render_dfg_png=render_dfg_png,
        )
