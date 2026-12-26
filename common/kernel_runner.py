"""End-to-end kernel execution and verification on Zeonica and VectorCGRA RTL.

Bridges Neura's compiled ``tmp-generated-instructions.yaml`` with:
  1. Native C/C++ Golden execution (``clang`` / ``clang++`` with ``-fwrapv``).
  2. Zeonica cycle-accurate simulation (``tools/zeonica_runner/main.go``) with
     compact per-cycle PE & DataFlow trace export.
  3. VectorCGRA ``CgraRTL`` hardware simulation via ``ScriptFactory``.

All three consume the exact same word-addressed shared memory image (arrays
separated by guard words) and the same argument-patched instruction YAML.
"""

from __future__ import annotations

import atexit
import json
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

import yaml

GUARD_WORD = 0x13572468
GUARD_GAP = 2
DEFAULT_ARRAY_LEN = 32
DEFAULT_SCALAR_VAL = 3
MAX_REPORTED_DIFFS = 32

_ARG_RE = re.compile(r"^%?((?:ptr|val|arg)\d+)$")
_BAD_OPERANDS = ("UNRESOLVED", "UNSUPPORTED_CONSTANT")


def to_int32(v: int) -> int:
    v = int(v) & 0xFFFFFFFF
    return v - (1 << 32) if (v & 0x80000000) else v


def wrap_signed(v: int, nbits: int) -> int:
    """Wraps v to an nbits-wide two's-complement value, as the datapath stores it."""
    mask = (1 << nbits) - 1
    v = int(v) & mask
    return v - (1 << nbits) if (v >> (nbits - 1)) & 1 else v


@dataclass
class ArgSpec:
    index: int
    name: str
    kind: str  # "array" | "scalar"
    base: int = 0
    length: int = 0
    values: list[int] = field(default_factory=list)
    value: int = 0
    elem_type: str = "int"  # "int" | "float"


@dataclass
class KernelRunSpec:
    kernel_name: str
    cpp_function: str
    language: str  # "c" | "c++"
    returns_value: bool
    args: list[ArgSpec]
    memory_words: int
    initial_memory: list[int]
    guard_addrs: list[int]

    def arg_operand_values(self) -> dict[str, int]:
        """Maps the argument names in the Neura YAML to concrete values.

        `ptrN` is the base address of an array and `valN` is a scalar. Before
        coredac/neura#394, Neura wrote both as `argN`.
        """
        out: dict[str, int] = {}
        for a in self.args:
            name, value = ("ptr", a.base) if a.kind == "array" else ("val", a.value)
            out[f"{name}{a.index}"] = value
            out[f"arg{a.index}"] = value
        return out

    def to_memory_layout_dict(self) -> dict[str, Any]:
        return {
            "kernel": self.kernel_name,
            "memory_words": self.memory_words,
            "returns_value": self.returns_value,
            "initial_memory": self.initial_memory,
        }

    def to_summary_dict(self) -> dict[str, Any]:
        return {
            "kernel": self.kernel_name,
            "function": self.cpp_function,
            "language": self.language,
            "returns_value": self.returns_value,
            "memory_words": self.memory_words,
            "args": [
                {
                    "index": a.index,
                    "name": a.name,
                    "kind": a.kind,
                    "base": a.base,
                    "length": a.length,
                    "value": a.value,
                    "initial_preview": a.values[:16] if a.kind == "array" else None,
                }
                for a in self.args
            ],
        }


def _demangle_cpp_name(symbol: str, source_path: Optional[Path] = None) -> str:
    """Converts a mangled Itanium C++ symbol (e.g. _Z7my_axpyPKiS0_Pii) to 'my_axpy'."""
    sym = symbol.lstrip("@")
    if not sym.startswith("_Z"):
        return sym
    cppfilt = shutil.which("c++filt")
    if cppfilt:
        try:
            out = subprocess.check_output([cppfilt, sym], text=True, timeout=5).strip()
            # e.g. "dsp::scale(int const*)" -> "dsp::scale"
            if "(" in out:
                base = out.split("(", 1)[0].strip()
                if base:
                    return base
        except Exception:
            pass
    # Fallback regex for simple _Z<len><name>...
    m = re.match(r"^_Z(\d+)(.+)$", sym)
    if m:
        length = int(m.group(1))
        rest = m.group(2)
        if len(rest) >= length:
            return rest[:length]
    return sym


def _extract_balanced_parens(text: str, open_idx: int) -> Optional[str]:
    """Returns substring inside balanced '(' ... ')' starting at open_idx."""
    depth = 0
    for i in range(open_idx, len(text)):
        ch = text[i]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return text[open_idx + 1 : i]
    return None


def _split_top_level_commas(params_raw: str) -> list[str]:
    parts: list[str] = []
    depth = 0
    start = 0
    for i, ch in enumerate(params_raw):
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
        elif ch == "," and depth == 0:
            parts.append(params_raw[start:i])
            start = i + 1
    parts.append(params_raw[start:])
    return parts


def _parse_llvm_define(ll_text: str, preferred_symbol: Optional[str] = None) -> tuple[str, bool, list[tuple[str, str]]]:
    """Extracts (symbol_name, returns_value, [(param_name, kind), ...]) from LLVM IR define line.

    kind is 'array' for pointer params, 'scalar' otherwise.
    """
    define_re = re.compile(
        r"define\s+(?:[^{@]*?\s+)?(?P<ret>void|i\d+|float|double|ptr)\s+@(?P<sym>\"[^\"]+\"|[^\s(]+)\s*\(",
        re.MULTILINE,
    )
    matches = list(define_re.finditer(ll_text))
    if not matches:
        raise ValueError("Could not find a function definition in LLVM IR.")

    chosen = None
    if preferred_symbol:
        clean_pref = preferred_symbol.lstrip("@").strip('"')
        for m in matches:
            if m.group("sym").strip('"') == clean_pref:
                chosen = m
                break
    if chosen is None:
        # Pick first non-main function
        for m in matches:
            if m.group("sym").strip('"') != "main":
                chosen = m
                break
    if chosen is None:
        chosen = matches[0]

    sym = chosen.group("sym").strip('"')
    returns_value = chosen.group("ret").strip() != "void"
    params_raw = (_extract_balanced_parens(ll_text, chosen.end() - 1) or "").strip()
    params: list[tuple[str, str]] = []
    if params_raw:
        for idx, part in enumerate(_split_top_level_commas(params_raw)):
            tok = part.strip()
            if not tok:
                continue
            kind = "array" if (re.search(r"\bptr\b", tok) or "*" in tok) else "scalar"
            name_m = re.search(r"%([A-Za-z_][A-Za-z0-9_.]*)\s*$", tok)
            pname = name_m.group(1) if name_m else f"arg{idx}"
            params.append((pname, kind))
    return sym, returns_value, params


def infer_kernel_spec(
    source_path: Path,
    llvm_ir_path: Optional[Path],
    kernel_name: str,
    user_inputs: Optional[dict[str, Any]] = None,
) -> KernelRunSpec:
    """Builds a concrete KernelRunSpec with shared memory layout and guard words."""
    user_inputs = user_inputs or {}
    ext = source_path.suffix.lower()
    language = "c++" if ext in (".cpp", ".cc", ".cxx", ".hpp") else "c"

    sym = kernel_name
    returns_value = False
    param_defs: list[tuple[str, str]] = []

    if llvm_ir_path and llvm_ir_path.is_file():
        sym, returns_value, param_defs = _parse_llvm_define(
            llvm_ir_path.read_text(encoding="utf-8", errors="ignore"),
            preferred_symbol=kernel_name,
        )

    cpp_func = _demangle_cpp_name(sym, source_path)
    default_len = int(user_inputs.get("array_len") or DEFAULT_ARRAY_LEN)
    default_len = max(4, min(default_len, 256))
    user_args = user_inputs.get("args") if isinstance(user_inputs.get("args"), list) else []

    args: list[ArgSpec] = []
    mem: list[int] = []
    guard_addrs: list[int] = []

    for idx, (inferred_name, kind) in enumerate(param_defs):
        override = user_args[idx] if idx < len(user_args) and isinstance(user_args[idx], dict) else {}
        arg_name = str(override.get("name") or inferred_name or f"arg{idx}")
        if kind == "array":
            if isinstance(override.get("values"), list) and override["values"]:
                vals = [to_int32(int(x)) for x in override["values"]]
            else:
                # Deterministic non-trivial test values so bugs show up clearly.
                vals = [((idx + 1) * (i + 1)) % 17 for i in range(default_len)]
            base = len(mem)
            mem.extend(vals)
            args.append(ArgSpec(
                index=idx,
                name=arg_name,
                kind="array",
                base=base,
                length=len(vals),
                values=vals,
            ))
            for _ in range(GUARD_GAP):
                guard_addrs.append(len(mem))
                mem.append(GUARD_WORD)
        else:
            if "value" in override and override["value"] is not None:
                val = to_int32(int(override["value"]))
            else:
                val = DEFAULT_SCALAR_VAL
            args.append(ArgSpec(
                index=idx,
                name=arg_name,
                kind="scalar",
                value=val,
            ))

    if not mem:
        # Kernel takes no pointer arguments; still provide a minimal 16-word memory image.
        mem = [GUARD_WORD] * 16
        guard_addrs = list(range(16))

    return KernelRunSpec(
        kernel_name=cpp_func,
        cpp_function=cpp_func,
        language=language,
        returns_value=returns_value,
        args=args,
        memory_words=len(mem),
        initial_memory=mem,
        guard_addrs=guard_addrs,
    )


def patch_neura_yaml(spec: KernelRunSpec, neura_yaml: Path, out_yaml: Path) -> dict[str, Any]:
    """Replaces symbolic ptrN / valN operands with concrete #base / #value immediates."""
    root = yaml.safe_load(neura_yaml.read_text(encoding="utf-8"))
    if not root or "array_config" not in root:
        raise ValueError(f"{neura_yaml} has no array_config")

    values = spec.arg_operand_values()
    replaced: list[tuple[str, int]] = []
    problems: list[str] = []
    opcodes: set[str] = set()

    for core in root["array_config"].get("cores", []):
        for entry in core.get("entries", []):
            for inst in entry.get("instructions", []):
                for op in inst.get("operations", []):
                    opcodes.add(str(op.get("opcode", "")))
                    for key in ("src_operands", "dst_operands"):
                        for opnd in op.get(key, []) or []:
                            text = str(opnd.get("operand", ""))
                            m = _ARG_RE.match(text)
                            if m:
                                name = m.group(1)
                                if name not in values:
                                    problems.append(
                                        f"{op.get('opcode')} uses {name}, but kernel has only {len(spec.args)} args"
                                    )
                                    continue
                                opnd["operand"] = f"#{values[name]}"
                                replaced.append((name, values[name]))
                            elif any(bad in text for bad in _BAD_OPERANDS):
                                problems.append(f"{op.get('opcode')} has unresolved operand {text}")

    if problems:
        raise ValueError("Neura YAML cannot be patched:\n  " + "\n  ".join(problems))

    out_yaml.write_text(yaml.safe_dump(root, sort_keys=False), encoding="utf-8")
    cfg = root["array_config"]
    return {
        "compiled_ii": int(cfg.get("compiled_ii", 1)),
        "columns": int(cfg.get("columns", 4)),
        "rows": int(cfg.get("rows", 4)),
        "opcodes": sorted(opcodes),
        "arg_replacements": sorted(set(replaced)),
        "num_cores": len(cfg.get("cores", [])),
    }


def run_c_golden(source_path: Path, spec: KernelRunSpec, work_dir: Path) -> dict[str, Any]:
    """Compiles and executes a native C/C++ harness to produce the reference result."""
    work_dir.mkdir(parents=True, exist_ok=True)
    if not re.match(r"^[A-Za-z_][A-Za-z0-9_:]*$", spec.cpp_function):
        raise ValueError(f"Unsafe or unsupported C/C++ function identifier: {spec.cpp_function!r}")
    src_resolved = str(source_path.resolve())
    if any(ch in src_resolved for ch in ('"', "\n", "\r")):
        raise ValueError(f"Unsupported characters in source path: {src_resolved!r}")
    is_cxx = spec.language == "c++"
    init = ",".join(str(v) for v in spec.initial_memory)
    call_args = []
    for arg in spec.args:
        if arg.kind == "array":
            call_args.append(f"(int*)(cg_mem + {arg.base})" if is_cxx else f"(void*)(cg_mem + {arg.base})")
        else:
            call_args.append(str(arg.value))
    call_expr = f"{spec.cpp_function}({', '.join(call_args)})"
    ret_code = (
        f"  long long cg_ret = (long long)({call_expr});\n"
        if spec.returns_value
        else f"  {call_expr};\n  long long cg_ret = 0;\n"
    )
    src_abs = src_resolved.replace("\\", "\\\\")
    harness_src = (
        "/* Auto-generated by CGRA-Flow kernel_runner */\n"
        "#include <stdio.h>\n"
        "#include <stdint.h>\n"
        "#define main cgra_flow_orig_main\n"
        f'#include "{src_abs}"\n'
        "#undef main\n\n"
        f"static int32_t cg_mem[{spec.memory_words}] = {{{init}}};\n\n"
        "int main(void) {\n"
        f"{ret_code}"
        '  printf("{\\"return\\": %lld, \\"memory\\": [", cg_ret);\n'
        f"  for (int i = 0; i < {spec.memory_words}; ++i)\n"
        '    printf(i ? ",%d" : "%d", (int)cg_mem[i]);\n'
        '  printf("]}\\n");\n'
        "  return 0;\n"
        "}\n"
    )
    ext = ".cpp" if is_cxx else ".c"
    harness_path = work_dir / f"golden_harness{ext}"
    harness_path.write_text(harness_src, encoding="utf-8")
    exe_path = work_dir / "golden_bin"

    if is_cxx:
        cc = os.environ.get("HOST_CXX") or shutil.which("clang++") or shutil.which("g++") or "g++"
        std = "-std=c++17"
    else:
        cc = os.environ.get("HOST_CC") or shutil.which("clang") or shutil.which("gcc") or "gcc"
        std = "-std=gnu11"

    cmd = [cc, std, "-O1", "-w", "-fwrapv", f"-I{source_path.parent}", str(harness_path), "-o", str(exe_path)]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    if proc.returncode != 0:
        raise RuntimeError(f"Failed to compile C Golden harness: {(proc.stderr or proc.stdout).strip()[:800]}")

    run_proc = subprocess.run([str(exe_path)], capture_output=True, text=True, timeout=30)
    if run_proc.returncode != 0:
        raise RuntimeError(f"C Golden execution failed: {(run_proc.stderr or run_proc.stdout).strip()[:800]}")

    raw_out = run_proc.stdout.strip().splitlines()[-1]
    data = json.loads(raw_out)
    return {
        "return": to_int32(int(data["return"])) if spec.returns_value else 0,
        "memory": [to_int32(int(x)) for x in data["memory"]],
    }


def compare_against_golden(
    spec: KernelRunSpec,
    golden: dict[str, Any],
    actual: dict[str, Any],
    data_bitwidth: int = 32,
) -> dict[str, Any]:
    """Compares simulator/RTL memory image and return value against C Golden.

    ``data_bitwidth`` is the width of the datapath that produced ``actual``.
    The golden values (computed with 32-bit ints) are wrapped to that width
    first, which matches the hardware for add/sub/mul/logic. Kernels that
    divide, shift right or compare values that do not fit can still differ.
    """
    def fit(v: Any) -> Any:
        return wrap_signed(v, data_bitwidth) if isinstance(v, int) and data_bitwidth < 32 else v

    g_mem = [fit(v) for v in golden["memory"]]
    a_mem = actual.get("memory") or []
    guard_set = set(spec.guard_addrs)

    stray_writes: list[dict[str, int]] = []
    for addr in spec.guard_addrs:
        got = a_mem[addr] if addr < len(a_mem) else None
        if got != fit(GUARD_WORD):
            stray_writes.append({"addr": addr, "expected": fit(GUARD_WORD), "actual": got})

    arrays_report: list[dict[str, Any]] = []
    total_mismatches = 0
    for arg in spec.args:
        if arg.kind != "array":
            continue
        diffs: list[dict[str, Any]] = []
        changed_from_init = False
        for offset in range(arg.length):
            addr = arg.base + offset
            exp = g_mem[addr]
            got = a_mem[addr] if addr < len(a_mem) else None
            if exp != fit(spec.initial_memory[addr]):
                changed_from_init = True
            if got != exp:
                total_mismatches += 1
                if len(diffs) < MAX_REPORTED_DIFFS:
                    diffs.append({"index": offset, "addr": addr, "expected": exp, "actual": got})
        arrays_report.append({
            "name": arg.name,
            "base": arg.base,
            "length": arg.length,
            "modified": changed_from_init,
            "passed": len(diffs) == 0,
            "mismatches": diffs,
            "expected_preview": g_mem[arg.base : arg.base + min(arg.length, 16)],
            "actual_preview": a_mem[arg.base : arg.base + min(arg.length, 16)],
        })

    ret_report = None
    if spec.returns_value:
        exp_ret = fit(golden["return"])
        got_ret = actual.get("return")
        ret_ok = (got_ret == exp_ret) and (actual.get("returned", True) is not False)
        ret_report = {
            "expected": exp_ret,
            "actual": got_ret,
            "passed": ret_ok,
        }

    timed_out = bool(actual.get("timed_out"))
    passed = (
        not timed_out
        and total_mismatches == 0
        and len(stray_writes) == 0
        and (ret_report is None or ret_report["passed"])
    )

    return {
        "passed": passed,
        "timed_out": timed_out,
        "cycles": actual.get("cycles"),
        "wall_seconds": actual.get("wall_seconds"),
        "mismatched_words": total_mismatches,
        "stray_writes": stray_writes[:MAX_REPORTED_DIFFS],
        "return": ret_report,
        "arrays": arrays_report,
    }


def ensure_zeonica_runner(repo_root: Path, build_dir: Path) -> Path:
    """Returns path to the compiled zeonica-runner binary, building it once if needed."""
    prebuilt = Path("/usr/local/bin/zeonica-runner")
    if prebuilt.is_file() and os.access(prebuilt, os.X_OK):
        return prebuilt

    cached = build_dir / "zeonica-runner"
    src_go = repo_root / "tools" / "zeonica_runner" / "main.go"
    if not src_go.is_file():
        raise FileNotFoundError(f"Zeonica runner source not found: {src_go}")

    zeonica_dir = repo_root / "zeonica"
    if not (zeonica_dir / "go.mod").is_file():
        raise FileNotFoundError(f"Zeonica submodule not initialized at {zeonica_dir}")

    latest_src_mtime = max(
        src_go.stat().st_mtime,
        (zeonica_dir / "go.mod").stat().st_mtime,
        *(p.stat().st_mtime for p in zeonica_dir.rglob("*.go")),
    )
    if cached.is_file() and cached.stat().st_mtime >= latest_src_mtime:
        return cached

    go_bin = shutil.which("go")
    if not go_bin:
        raise RuntimeError("Go toolchain (`go`) not found on PATH; cannot build zeonica-runner.")

    cached.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        [go_bin, "build", "-o", str(cached.resolve()), str(src_go.resolve())],
        cwd=str(zeonica_dir),
        capture_output=True,
        text=True,
        timeout=180,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"Failed to build zeonica-runner: {(proc.stderr or proc.stdout).strip()[:800]}")
    return cached


def run_zeonica_simulation(
    patched_yaml: Path,
    spec: KernelRunSpec,
    rows: int,
    columns: int,
    work_dir: Path,
    repo_root: Path,
    build_dir: Path,
    enable_trace: bool = True,
) -> tuple[dict[str, Any], Optional[Path]]:
    """Executes patched_yaml on Zeonica and returns (raw_result_dict, trace_json_path)."""
    work_dir.mkdir(parents=True, exist_ok=True)
    runner = ensure_zeonica_runner(repo_root, build_dir)

    layout_path = work_dir / "memory.json"
    layout_path.write_text(json.dumps(spec.to_memory_layout_dict()), encoding="utf-8")

    arch_path = work_dir / "zeonica_arch.yaml"
    arch_cfg = {
        "cgra_defaults": {"rows": int(rows), "columns": int(columns)},
        "tile_defaults": {"num_registers": 32, "local_memory_words": max(256, spec.memory_words * 2), "vector_lanes": 1},
        "simulator": {
            "logging": {"enabled": bool(enable_trace), "enableTrace": bool(enable_trace)},
            "device": {"memory_mode": "shared"},
        },
    }
    arch_path.write_text(yaml.safe_dump(arch_cfg, sort_keys=False), encoding="utf-8")

    out_path = work_dir / "zeonica_result.json"
    trace_path = (work_dir / "zeonica_trace.json") if enable_trace else None

    cmd = [
        str(runner),
        "-program", str(patched_yaml),
        "-memory", str(layout_path),
        "-arch", str(arch_path),
        "-out", str(out_path),
    ]
    if trace_path is not None:
        cmd.extend(["-trace-out", str(trace_path)])

    raw_trace_tmp = Path(f"{out_path}.raw.trace.log")
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    finally:
        if raw_trace_tmp.is_file():
            raw_trace_tmp.unlink(missing_ok=True)
    if proc.returncode != 0:
        raise RuntimeError(f"Zeonica simulation failed: {(proc.stderr or proc.stdout).strip()[:800]}")

    res = json.loads(out_path.read_text(encoding="utf-8"))
    return res, (trace_path if trace_path and trace_path.is_file() else None)


_VCGRA_SUBPROCESS_SCRIPT = r"""
import hashlib, json, math, re, sys, time, yaml
from pathlib import Path

repo_root = str(Path(sys.argv[1]).resolve())
prog_path = str(Path(sys.argv[2]).resolve())
layout_path = str(Path(sys.argv[3]).resolve())
out_path = str(Path(sys.argv[4]).resolve())
max_cycles = int(sys.argv[5])
req_backend = sys.argv[6] if len(sys.argv) > 6 else "auto"
cache_root = Path(sys.argv[7]).resolve() if len(sys.argv) > 7 and sys.argv[7] else None
# Neura architecture.yaml the kernel was mapped onto; needed for express links.
arch_path = Path(sys.argv[8]).resolve() if len(sys.argv) > 8 and sys.argv[8] else None
# Datapath width of the generated hardware (8, 16 or 32).
data_nbits = int(sys.argv[9]) if len(sys.argv) > 9 and sys.argv[9] else 32
if data_nbits not in (8, 16, 32):
    sys.exit(f"Unsupported data bitwidth {data_nbits}; use 8, 16 or 32.")
data_mask = (1 << data_nbits) - 1

def to_signed(v):
    v = int(v) & data_mask
    return v - (1 << data_nbits) if (v >> (data_nbits - 1)) & 1 else v

import fcntl, os, shutil
if not shutil.which("verilator") and Path("/WORK_REPO/verilator/bin/verilator").is_file():
    os.environ["PATH"] = "/WORK_REPO/verilator/bin:" + os.environ.get("PATH", "")

sys.path.insert(0, repo_root)
sys.path.insert(0, str(Path(repo_root) / "VectorCGRA"))

from pymtl3 import *
from pymtl3.passes.backends.verilog import VerilogVerilatorImportPass
from pymtl3.passes.sim.PrepareSimPass import b1
from pymtl3.stdlib.test_utils import config_model_with_cmdline_opts
try:
    from pymtl3.stdlib.test_utils.test_helpers import finalize_verilator
except ImportError:
    finalize_verilator = lambda th: None
from VectorCGRA.cgra.CgraRTL import CgraRTL
from VectorCGRA.cgra.CgraTemplateRTL import CgraTemplateRTL
from VectorCGRA.multi_cgra.arch_parser.ArchParser import ArchParser
from VectorCGRA.fu.flexible.FlexibleFuRTL import FlexibleFuRTL
from VectorCGRA.fu.single.AdderRTL import AdderRTL
from VectorCGRA.fu.single.CompRTL import CompRTL
from VectorCGRA.fu.single.ConstRTL import ConstRTL
from VectorCGRA.fu.single.DivRTL import DivRTL
from VectorCGRA.fu.single.GepRTL import GepRTL
from VectorCGRA.fu.single.GrantRTL import GrantRTL
from VectorCGRA.fu.single.LogicRTL import LogicRTL
from VectorCGRA.fu.single.MemUnitRTL import MemUnitRTL
from VectorCGRA.fu.single.MulRTL import MulRTL
from VectorCGRA.fu.single.PhiRTL import PhiRTL
from VectorCGRA.fu.single.RetRTL import RetRTL
from VectorCGRA.fu.single.SelRTL import SelRTL
from VectorCGRA.fu.single.ShifterRTL import ShifterRTL
from VectorCGRA.lib.basic.val_rdy.ifcs import RecvIfcRTL
from VectorCGRA.lib.basic.val_rdy.SourceRTL import SourceRTL
from VectorCGRA.lib.cmd_type import *
from VectorCGRA.lib.messages import *
from VectorCGRA.lib.util.common import *
from VectorCGRA.validation.script_generator import ScriptFactory

def to_int32(v):
    v &= 0xFFFFFFFF
    return v - (1 << 32) if v & 0x80000000 else v

def next_pow2(n):
    return 1 << max(0, math.ceil(math.log2(max(n, 1))))

class Collector(Component):
    def construct(s, PktType):
        s.recv = RecvIfcRTL(PktType)
        s.recv.rdy //= 1
        s.records = []
        s.complete_seen = OutPort(b1)
        s.num_load_responses = 0

        @update_ff
        def collect():
            if s.reset:
                s.complete_seen <<= 0
            elif s.recv.val:
                payload = s.recv.msg.payload
                cmd = int(payload.cmd)
                s.records.append({
                    "cmd": cmd,
                    "src": int(s.recv.msg.src),
                    "data": int(payload.data.payload),
                    "predicate": int(payload.data.predicate),
                    "addr": int(payload.data_addr),
                })
                if cmd == CMD_COMPLETE:
                    s.complete_seen <<= 1
                elif cmd == CMD_LOAD_RESPONSE:
                    s.num_load_responses += 1

class Harness(Component):
    def construct(s, cfg, ctrl_pkts, query_pkts, drain_cycles):
        CtrlPktType = cfg["IntraCgraPktType"]
        DataType = cfg["DataType"]
        DataAddrType = cfg["DataAddrType"]
        width, height = cfg["width"], cfg["height"]

        s.src_ctrl = SourceRTL(CtrlPktType, ctrl_pkts)
        s.src_query = SourceRTL(CtrlPktType, query_pkts)
        s.collector = Collector(CtrlPktType)
        s.num_queries = len(query_pkts)

        param = cfg["param_cgra"]
        if param is not None:
            # Express links: build the fabric from the architecture's tiles and links.
            s.dut = CgraTemplateRTL(
                cfg["CgraPayloadType"],
                cfg["num_cgra_rows"], cfg["num_cgra_columns"],
                param.rows, param.columns, cfg["ctrl_mem_size"],
                cfg["data_mem_size_global"], cfg["data_mem_size_per_bank"],
                cfg["num_banks_per_cgra"], cfg["num_registers_per_reg_bank"],
                cfg["ctrl_mem_size"], 0, True,
                FlexibleFuRTL, cfg["fu_list"],
                param.getValidTiles(), param.getValidLinks(), param.dataSPM,
                cfg["controller2addr_map"], cfg["idTo2d_map"],
                is_multi_cgra=False,
            )
        else:
            s.dut = CgraRTL(
                cfg["CgraPayloadType"],
                cfg["num_cgra_rows"], cfg["num_cgra_columns"],
                width, height, cfg["ctrl_mem_size"],
                cfg["data_mem_size_global"], cfg["data_mem_size_per_bank"],
                cfg["num_banks_per_cgra"], cfg["num_registers_per_reg_bank"],
                cfg["ctrl_mem_size"], 0, True,
                FlexibleFuRTL, cfg["fu_list"], cfg["cgra_topology"],
                cfg["controller2addr_map"], cfg["idTo2d_map"],
                is_multi_cgra=False,
            )
        s.dut.cgra_id //= 0
        s.collector.recv //= s.dut.send_to_cpu_pkt
        s.dut.address_lower //= DataAddrType(cfg["controller2addr_map"][0][0])
        s.dut.address_upper //= DataAddrType(cfg["controller2addr_map"][0][1])

        # CgraTemplateRTL has no boundary ports in single-CGRA mode.
        for col in (range(width) if param is None else ()):
            for side in ("north", "south"):
                getattr(s.dut, f"send_data_on_boundary_{side}")[col].rdy //= 0
                getattr(s.dut, f"recv_data_on_boundary_{side}")[col].val //= 0
                getattr(s.dut, f"recv_data_on_boundary_{side}")[col].msg //= DataType()
        for row in (range(height) if param is None else ()):
            for side in ("west", "east"):
                getattr(s.dut, f"send_data_on_boundary_{side}")[row].rdy //= 0
                getattr(s.dut, f"recv_data_on_boundary_{side}")[row].val //= 0
                getattr(s.dut, f"recv_data_on_boundary_{side}")[row].msg //= DataType()

        DrainType = mk_bits(max(1, clog2(drain_cycles + 2)))
        s.drain = Wire(DrainType)

        @update_ff
        def drain_counter():
            if s.reset:
                s.drain <<= 0
            elif s.collector.complete_seen & (s.drain < drain_cycles):
                s.drain <<= s.drain + 1

        @update
        def mux_cpu_pkt():
            s.dut.recv_from_cpu_pkt.val @= s.src_ctrl.send.val
            s.dut.recv_from_cpu_pkt.msg @= s.src_ctrl.send.msg
            s.src_ctrl.send.rdy @= s.dut.recv_from_cpu_pkt.rdy
            s.src_query.send.rdy @= 0
            if s.collector.complete_seen & (s.drain >= drain_cycles) & ~s.src_ctrl.send.val:
                s.dut.recv_from_cpu_pkt.val @= s.src_query.send.val
                s.dut.recv_from_cpu_pkt.msg @= s.src_query.send.msg
                s.src_query.send.rdy @= s.dut.recv_from_cpu_pkt.rdy
                s.src_ctrl.send.rdy @= 0

    def done(s):
        return (s.src_ctrl.done() and s.src_query.done()
                and s.collector.num_load_responses >= s.num_queries)

t0 = time.time()
layout = json.loads(Path(layout_path).read_text())
program = yaml.safe_load(Path(prog_path).read_text())
arr = program["array_config"]
width, height, ii = int(arr["columns"]), int(arr["rows"]), int(arr["compiled_ii"])

opcodes = {
    op["opcode"]
    for core in arr.get("cores", [])
    for entry in core.get("entries", [])
    for inst in entry.get("instructions", [])
    for op in inst.get("operations", [])
}

fu_list = [AdderRTL, MulRTL, LogicRTL, ShifterRTL, PhiRTL, ConstRTL,
           CompRTL, GrantRTL, MemUnitRTL, SelRTL, RetRTL]
if any("DIV" in o or "REM" in o for o in opcodes):
    fu_list.append(DivRTL)
if "GEP_2D" in opcodes:
    fu_list.append(GepRTL)

num_cgra_columns, num_cgra_rows = 4, 1
num_cgras = num_cgra_columns * num_cgra_rows
num_banks_per_cgra = 2
data_words = max(128, next_pow2(layout["memory_words"]))
data_mem_size_per_bank = data_words // num_banks_per_cgra
per_cgra = data_mem_size_per_bank * num_banks_per_cgra
data_mem_size_global = per_cgra * num_cgras
ctrl_mem_size = max(32, next_pow2(ii + 1))
# Neura allocates 4 register banks x 8 regs = 32 regs ($0..$7, $8..$15, ...).
num_registers_per_reg_bank = 8
_diag_ports = {"NORTHWEST", "NORTHEAST", "SOUTHEAST", "SOUTHWEST"}
uses_diag_links = any(
    str(o.get("operand", "")).upper() in _diag_ports
    for core in arr.get("cores", [])
    for entry in core.get("entries", [])
    for inst in entry.get("instructions", [])
    for op in inst.get("operations", [])
    for o in (op.get("src_operands", []) + op.get("dst_operands", []))
)
# Ports named "X<dx>Y<dy>" lead to non-adjacent tiles (express links). CgraRTL
# only wires a mesh or king mesh, so those kernels run on CgraTemplateRTL built
# from the same architecture Neura mapped onto.
_express_port_re = re.compile(r"^X-?\d+Y-?\d+$")
uses_express_links = any(
    _express_port_re.match(str(o.get("operand", "")).upper())
    for core in arr.get("cores", [])
    for entry in core.get("entries", [])
    for inst in entry.get("instructions", [])
    for op in inst.get("operations", [])
    for o in (op.get("src_operands", []) + op.get("dst_operands", []))
)
param_cgra = None
vcgra_arch_text = ""
if uses_express_links:
    if arch_path is None or not arch_path.is_file():
        sys.exit("The kernel uses links between non-adjacent tiles, but no architecture "
                 "file was given to build them in RTL.")
    if "GEP_2D" in opcodes:
        sys.exit("GEP_2D is not supported on architectures with express links yet.")
    neura_arch = yaml.safe_load(arch_path.read_text()) or {}
    neura_per_cgra = neura_arch.get("per_cgra_defaults") or {}
    base_topology = str(neura_per_cgra.get("base_topology", "mesh")).lower()
    tile_fu_types = ["add", "mul", "logic", "shift", "phi", "constant", "cmp",
                     "grant", "mem", "sel", "return"]
    if DivRTL in fu_list:
        tile_fu_types.append("div")
    link_keys = ("src_cgra_x", "src_cgra_y", "dst_cgra_x", "dst_cgra_y",
                 "src_tile_x", "src_tile_y", "dst_tile_x", "dst_tile_y", "existence")
    vcgra_arch = {
        "multi_cgra_defaults": {"rows": 1, "columns": 1},
        "cgra_defaults": {
            "rows": height, "columns": width,
            "configMemSize": max(32, next_pow2(ii + 1)),
            # Same choice as the design exporter: VectorCGRA builds a ring
            # inside a CGRA as a mesh.
            "base_topology": "king_mesh" if base_topology == "king_mesh" else "mesh",
            # Same per-tile port limit Neura mapped with.
            "max_ports_per_tile": int(neura_per_cgra.get("max_ports_per_tile", 8)),
        },
        "tile_defaults": {"num_registers": 32, "fu_types": tile_fu_types},
        "link_overrides": [
            {k: ov[k] for k in link_keys if k in ov}
            for ov in (neura_arch.get("link_overrides") or [])
        ],
    }
    # Disabled tiles are left out of the fabric, as in the generated design.
    # Every other tile gets the full FU list above.
    absent_tiles = [
        dict({k: ov.get(k, 0) for k in ("cgra_x", "cgra_y", "tile_x", "tile_y")}, existence=False)
        for ov in (neura_arch.get("tile_overrides") or [])
        if ov.get("existence", True) is False
    ]
    if absent_tiles:
        vcgra_arch["tile_overrides"] = absent_tiles
    vcgra_arch_text = yaml.safe_dump(vcgra_arch, sort_keys=True)
    vcgra_arch_path = Path(out_path).parent / "vcgra_arch.yaml"
    vcgra_arch_path.write_text(vcgra_arch_text)
    param_cgra = ArchParser(str(vcgra_arch_path)).parse_cgras()[0][0]
if uses_express_links:
    cgra_topology = "Template"
else:
    cgra_topology = "KingMesh" if uses_diag_links else "Mesh"
# CgraTemplateRTL tiles always have 8 ports.
num_tile_inports = num_tile_outports = 8 if (uses_diag_links or uses_express_links) else 4
num_fu_inports, num_fu_outports = 4, 2
num_tiles = width * height

DataType = mk_data(data_nbits, 1)
DataAddrType = mk_bits(clog2(data_mem_size_global))
RegIdxType = mk_bits(clog2(num_registers_per_reg_bank))
CtrlType = mk_ctrl(num_fu_inports, num_fu_outports, num_tile_inports,
                   num_tile_outports, num_registers_per_reg_bank)
CtrlAddrType = mk_bits(clog2(ctrl_mem_size))
CgraPayloadType = mk_cgra_payload(DataType, DataAddrType, CtrlType, CtrlAddrType)
IntraCgraPktType = mk_intra_cgra_pkt(num_cgra_columns, num_cgra_rows, num_tiles, CgraPayloadType)

cfg = {
    "fu_list": fu_list, "width": width, "height": height, "ii": ii,
    "cgra_topology": cgra_topology,
    "param_cgra": param_cgra,
    "num_cgra_columns": num_cgra_columns, "num_cgra_rows": num_cgra_rows,
    "ctrl_mem_size": ctrl_mem_size,
    "data_mem_size_global": data_mem_size_global,
    "data_mem_size_per_bank": data_mem_size_per_bank,
    "num_banks_per_cgra": num_banks_per_cgra,
    "num_registers_per_reg_bank": num_registers_per_reg_bank,
    "controller2addr_map": {i: [i * per_cgra, (i + 1) * per_cgra - 1] for i in range(num_cgras)},
    "idTo2d_map": {i: [i % num_cgra_columns, i // num_cgra_columns] for i in range(num_cgras)},
    "DataType": DataType, "DataAddrType": DataAddrType, "RegIdxType": RegIdxType,
    "CtrlType": CtrlType, "CtrlAddrType": CtrlAddrType,
    "CgraPayloadType": CgraPayloadType, "IntraCgraPktType": IntraCgraPktType,
    "TileInType": mk_bits(clog2(num_tile_inports + num_fu_inports + 1)),
    "FuInType": mk_bits(clog2(num_fu_inports + 1)),
    "FuOutType": mk_bits(clog2(num_fu_outports + 1)),
}

preload_pkts = [
    IntraCgraPktType(payload=CgraPayloadType(
        cmd=CMD_STORE_REQUEST,
        data=DataType(v & data_mask, 1),
        data_addr=DataAddrType(addr)))
    for addr, v in enumerate(layout["initial_memory"])
]

factory = ScriptFactory(
    path=prog_path, CtrlType=CtrlType, IntraCgraPktType=IntraCgraPktType,
    CgraPayloadType=CgraPayloadType, TileInType=cfg["TileInType"],
    FuOutType=cfg["FuOutType"], CMD_CONFIG_input=CMD_CONFIG,
    FuInType=cfg["FuInType"], ii=ii, loop_times=0,
    CMD_CONST_input=CMD_CONST,
    CMD_CONFIG_COUNT_PER_ITER_input=CMD_CONFIG_COUNT_PER_ITER,
    CMD_CONFIG_TOTAL_CTRL_COUNT_input=CMD_CONFIG_TOTAL_CTRL_COUNT,
    CMD_CONFIG_PROLOGUE_FU_input=CMD_CONFIG_PROLOGUE_FU,
    CMD_CONFIG_PROLOGUE_ROUTING_CROSSBAR_input=CMD_CONFIG_PROLOGUE_ROUTING_CROSSBAR,
    CMD_CONFIG_PROLOGUE_FU_CROSSBAR_input=CMD_CONFIG_PROLOGUE_FU_CROSSBAR,
    CMD_LAUNCH_input=CMD_LAUNCH, DataType=DataType, B1Type=b1, B2Type=b2,
    RegIdxType=RegIdxType, CtrlAddrType=CtrlAddrType,
    DataAddrType=DataAddrType, num_registers_per_reg_bank=num_registers_per_reg_bank,
    num_tile_ports=num_tile_inports,
    port_maps=param_cgra.port_maps if param_cgra is not None else None,
)
per_tile = factory.makeVectorCGRAPkts()
kernel_pkts = []
for key in sorted(per_tile, key=lambda xy: (xy[1], xy[0])):
    kernel_pkts.extend(per_tile[key])

query_pkts = [
    IntraCgraPktType(payload=CgraPayloadType(
        cmd=CMD_LOAD_REQUEST, data_addr=DataAddrType(addr)))
    for addr in range(layout["memory_words"])
]

def _run_harness(use_verilator):
    lock_fh = None
    try:
        th = Harness(cfg, preload_pkts + kernel_pkts, query_pkts, drain_cycles=16)
        if use_verilator:
            if cache_root is not None:
                if cgra_topology == "Template":
                    # Each set of links is its own fabric.
                    topo_tag = "_links" + hashlib.sha1(vcgra_arch_text.encode()).hexdigest()[:12]
                else:
                    topo_tag = "" if cgra_topology == "Mesh" else f"_{cgra_topology.lower()}"
                vdir = cache_root / f"cgra_{width}x{height}{topo_tag}_w{data_nbits}_d{data_words}_c{ctrl_mem_size}"
                vdir.mkdir(parents=True, exist_ok=True)
                lock_fh = open(vdir / ".verilator.lock", "w")
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
                os.chdir(str(vdir))
            th.elaborate()
            th.dut.set_metadata(
                VerilogVerilatorImportPass.vl_Wno_list,
                ["UNSIGNED", "UNOPTFLAT", "WIDTH", "WIDTHCONCAT", "ALWCOMBORDER"],
            )
            opts = {
                "test_verilog": "zeros",
                "test_yosys_verilog": False,
                "dump_textwave": False,
                "dump_vcd": False,
                "dump_vtb": "",
            }
            th = config_model_with_cmdline_opts(th, opts, duts=["dut"])
        else:
            th.elaborate()
        th.apply(DefaultPassGroup())
        th.sim_reset()

        cycles = 0
        complete_cycle = None
        total_budget = max_cycles + len(preload_pkts) + len(kernel_pkts) + len(query_pkts) + 64
        while not th.done() and cycles < total_budget:
            th.sim_tick()
            cycles += 1
            if complete_cycle is None and int(th.collector.complete_seen):
                complete_cycle = cycles

        mem = [None] * layout["memory_words"]
        ret_val = 0
        returned = False
        for rec in th.collector.records:
            if rec["cmd"] == CMD_LOAD_RESPONSE and rec["addr"] < len(mem):
                mem[rec["addr"]] = to_signed(rec["data"])
            elif rec["cmd"] == CMD_COMPLETE:
                ret_val = to_signed(rec["data"])
                returned = True

        done_flag = bool(th.done())
        if use_verilator:
            finalize_verilator(th)
        return done_flag, cycles, complete_cycle, returned, ret_val, mem
    finally:
        if lock_fh is not None:
            try:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
                lock_fh.close()
            except OSError:
                pass

has_verilator = bool(shutil.which("verilator"))
try_verilator = (req_backend == "verilator") or (req_backend == "auto" and has_verilator)

used_backend = "verilator" if try_verilator else "sim"
fallback_reason = None
if try_verilator:
    try:
        done_flag, cycles, complete_cycle, returned, ret_val, mem = _run_harness(True)
    except Exception as exc:
        if req_backend == "verilator":
            raise
        reason = f"Verilator failed, fell back to PyMTL3 sim: {type(exc).__name__}: {str(exc)[:300]}"
        print(reason, file=sys.stderr, flush=True)
        used_backend = "sim"
        fallback_reason = reason
        done_flag, cycles, complete_cycle, returned, ret_val, mem = _run_harness(False)
else:
    if req_backend == "auto" and not has_verilator:
        fallback_reason = "verilator binary not found on PATH; used PyMTL3 sim."
    done_flag, cycles, complete_cycle, returned, ret_val, mem = _run_harness(False)

res = {
    "simulator": "vectorcgra",
    "backend": used_backend,
    "data_bitwidth": data_nbits,
    "fallback_reason": fallback_reason,
    "done": done_flag,
    "timed_out": not done_flag,
    "cycles": complete_cycle if complete_cycle is not None else cycles,
    "total_cycles": cycles,
    "returned": returned,
    "return": ret_val,
    "memory": mem,
    "wall_seconds": round(time.time() - t0, 2),
}
Path(out_path).write_text(json.dumps(res))
"""


# RTL workers run in their own session so a timeout can kill the whole
# Verilator/compiler tree. That also keeps the server's Ctrl-C from reaching
# them, so kill any worker still running when this process exits.
_RTL_WORKER_PGIDS: set[int] = set()


@atexit.register
def _kill_rtl_workers() -> None:
    for pgid in list(_RTL_WORKER_PGIDS):
        try:
            os.killpg(pgid, signal.SIGKILL)
        except OSError:
            pass


def run_vectorcgra_rtl_simulation(
    patched_yaml: Path,
    spec: KernelRunSpec,
    work_dir: Path,
    repo_root: Path,
    max_cycles: int = 1200,
    timeout_seconds: int = 1200,
    backend: str = "auto",
    cache_dir: Optional[Path] = None,
    arch_yaml: Optional[Path] = None,
    data_bitwidth: int = 32,
) -> dict[str, Any]:
    """Runs patched_yaml on VectorCGRA CgraRTL in an isolated subprocess.

    ``data_bitwidth`` is the datapath width of the hardware to simulate (8, 16
    or 32); compare the result with ``compare_against_golden(...,
    data_bitwidth=...)`` of the same width.

    ``arch_yaml`` is the Neura ``architecture.yaml`` the kernel was mapped onto.
    Kernels that use links between non-adjacent tiles need it: they run on
    ``CgraTemplateRTL`` built with the same links.

    ``backend='auto'`` uses a shared Verilator build cache under ``cache_dir``
    when Verilator is available and the kernel uses only translatable FUs,
    falling back seamlessly to pure-Python PyMTL3 simulation otherwise.
    """
    work_dir.mkdir(parents=True, exist_ok=True)
    layout_path = work_dir / "memory.json"
    layout_path.write_text(json.dumps(spec.to_memory_layout_dict()), encoding="utf-8")

    script_path = work_dir / "run_vcgra_rtl.py"
    script_path.write_text(_VCGRA_SUBPROCESS_SCRIPT, encoding="utf-8")
    out_path = work_dir / "vcgra_result.json"

    cmd = [
        sys.executable,
        str(script_path),
        str(repo_root),
        str(patched_yaml),
        str(layout_path),
        str(out_path),
        str(max_cycles),
        str(backend or "auto"),
        str(cache_dir.resolve()) if cache_dir is not None else "",
        str(Path(arch_yaml).resolve()) if arch_yaml is not None else "",
        str(int(data_bitwidth)),
    ]
    proc = subprocess.Popen(
        cmd,
        cwd=str(work_dir),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    _RTL_WORKER_PGIDS.add(proc.pid)
    try:
        stdout, stderr = proc.communicate(timeout=timeout_seconds)
    except subprocess.TimeoutExpired as exc:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            proc.kill()
        proc.communicate()
        raise RuntimeError(
            f"VectorCGRA RTL simulation timed out after {timeout_seconds}s"
        ) from exc
    finally:
        _RTL_WORKER_PGIDS.discard(proc.pid)

    if proc.returncode != 0:
        err = (stderr or stdout or "").strip()
        raise RuntimeError(f"VectorCGRA RTL simulation failed: {err[-1200:]}")

    return json.loads(out_path.read_text(encoding="utf-8"))
