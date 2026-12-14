"""Non-CWD-mutating tool runners for RTL tests, Cacti, Yosys synthesis, and OpenROAD."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional, Sequence, Union


@dataclass(frozen=True)
class CactiResult:
    spm_power_mw: float
    spm_area_mm2: float


@dataclass(frozen=True)
class YosysResult:
    tile_area_mm2: float
    raw_output: str


@dataclass(frozen=True)
class RTLTestResult:
    returncode: int
    failed_count: int
    last_progress: int


def parse_cacti_output(output: str) -> Optional[CactiResult]:
    """Parses dynamic power (mW) and area (mm^2) from Cacti stdout."""
    if "Power Components:" not in output:
        return None
    try:
        energy_nj = float(
            output.split("Data array: Total dynamic read energy/access  (nJ): ")[1].split("\n")[0]
        )
        timing_ns = float(
            output.split("Data side (with Output driver) (ns): ")[1].split("\n")[0]
        )
        area_mm2 = float(output.split("Data array: Area (mm2): ")[1].split("\n")[0])
    except (IndexError, ValueError):
        return None
    if timing_ns <= 0:
        return None
    return CactiResult(spm_power_mw=energy_nj / timing_ns * 1000.0, spm_area_mm2=area_mm2)


def parse_yosys_area(output: str) -> Optional[float]:
    """Parses chip area (converted to mm^2) from mflowgen/Yosys stdout."""
    marker = "Chip area for top module '\\CgraTemplateRTL': "
    if marker not in output:
        return None
    try:
        area_um2 = float(output.split(marker)[1].split("\n")[0].strip())
    except (IndexError, ValueError):
        return None
    return area_um2 / 1_000_000.0


_VALID_CACTI_TECH_UM = (0.022, 0.032, 0.040, 0.045, 0.065, 0.090)


def _nearest_cacti_tech_um(tech_um: float) -> float:
    return min(_VALID_CACTI_TECH_UM, key=lambda v: abs(v - tech_um))


def run_cacti_estimation(
    repo_root: Union[str, Path],
    *,
    spm_size_kb: int,
    read_ports: int,
    write_ports: int,
    tech_um: Optional[float] = None,
) -> Optional[CactiResult]:
    """Generates a temporary Cacti config and runs Cacti without mutating global CWD."""
    cacti_dir = Path(repo_root).resolve() / "tools" / "cacti"
    template_path = cacti_dir / "spm_template.cfg"

    cfg_text = template_path.read_text(encoding="utf-8")
    cfg_text = (
        cfg_text.replace("[SPM_SIZE]", str(int(spm_size_kb) * 1024))
        .replace("[READ_PORT_COUNT]", str(int(read_ports)))
        .replace("[WRITE_PORT_COUNT]", str(int(write_ports)))
    )
    if tech_um is not None:
        snapped = _nearest_cacti_tech_um(float(tech_um))
        cfg_text = re.sub(
            r"(?m)^-technology\s+\(u\)\s+[0-9.]+",
            f"-technology (u) {snapped:.3f}",
            cfg_text,
        )

    fd, tmp_name = tempfile.mkstemp(prefix="spm_", suffix=".cfg", dir=str(cacti_dir))
    temp_cfg = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(cfg_text)
        proc = subprocess.run(
            [str(cacti_dir / "cacti"), "-infile", str(temp_cfg)],
            cwd=str(cacti_dir),
            capture_output=True,
            text=True,
            check=False,
        )
    finally:
        temp_cfg.unlink(missing_ok=True)
        Path(f"{temp_cfg}.out").unlink(missing_ok=True)
    return parse_cacti_output(proc.stdout)


def run_rtl_tests(
    repo_root: Union[str, Path],
    work_dir: Union[str, Path],
    *,
    on_line: Optional[Callable[[str], None]] = None,
    on_progress: Optional[Callable[[int], None]] = None,
) -> RTLTestResult:
    """Runs VectorCGRA pytest suites in `work_dir` without calling `os.chdir()`."""
    root = Path(repo_root).resolve()
    run_dir = Path(work_dir).resolve()
    run_dir.mkdir(parents=True, exist_ok=True)

    cmd = [
        "pytest",
        str(root / "VectorCGRA" / "cgra" / "test"),
        str(root / "VectorCGRA" / "multi_cgra" / "test" / "MeshMultiCgraTemplateRTL_test.py"),
        "--tb=short",
        "-v",
    ]
    progress_re = re.compile(r"\[\s*(\d+)\s*%\]")
    failed = 0
    last_progress = 0

    proc = subprocess.Popen(
        cmd,
        cwd=str(run_dir),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
        env={**os.environ, "PYTHONUNBUFFERED": "1"},
    )
    try:
        assert proc.stdout is not None
        for raw_line in proc.stdout:
            line = raw_line.rstrip()
            if on_line is not None:
                on_line(line)
            match = progress_re.search(line)
            if match:
                pct = int(match.group(1))
                if pct != last_progress:
                    last_progress = pct
                    if on_progress is not None:
                        on_progress(pct)
            if ".py" in line and ("FAILED" in line or "ERROR" in line or " F " in line):
                failed += 1
        proc.wait()
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.wait()

    return RTLTestResult(returncode=proc.returncode or 0, failed_count=failed, last_progress=last_progress)


def prepare_openroad_files(
    repo_root: Union[str, Path],
    *,
    platform_name: str,
    constraint_file: Union[str, Path],
    config_file: Union[str, Path],
    module_name: str = "CgraTemplateRTL",
    verilog_dir: Optional[Union[str, Path]] = None,
    orfs_flow_dir: Optional[Union[str, Path]] = None,
    run_sv2v: bool = False,
) -> Path:
    """Prepares Verilog, config.mk, and constraint.sdc for OpenROAD-flow-scripts.

    By default the generated SystemVerilog is handed to ORFS as-is and read by
    Yosys' slang frontend (`SYNTH_HDL_FRONTEND = slang` in docker/config.mk).
    Running sv2v first turns array-indexed muxes into dynamic part-selects that
    Yosys maps to huge shifters, roughly 4x-ing the instance count, so it is
    now opt-in via `run_sv2v=True`.

    Fixes legacy `constructDependencyFiles` bugs:
      - Never mutates global `os.getcwd()`
      - Avoids `shell=True` command injection
      - Preserves newline when rewriting the top module declaration (`module <name> (\\n`)
    """
    root = Path(repo_root).resolve()
    v_dir = Path(verilog_dir).resolve() if verilog_dir else root / "build" / "verilog"
    orfs_dir = (
        Path(orfs_flow_dir).resolve()
        if orfs_flow_dir
        else root / "tools" / "OpenROAD-flow-scripts" / "flow"
    )

    design_v = v_dir / "design.v"
    sv2v_converted = False
    if design_v.is_file():
        design_sv = v_dir / "design.sv"
        shutil.copy2(design_v, design_sv)
        if run_sv2v:
            sv2v_bin = root / "tools" / "sv2v" / "bin" / "sv2v"
            if sv2v_bin.is_file():
                subprocess.run(
                    [str(sv2v_bin), "--write=adjacent", str(design_sv)],
                    cwd=str(v_dir),
                    check=True,
                )
                sv2v_converted = True

        # Standardize top module name while preserving line breaks and port-list
        # formatting: PyMTL3 SystemVerilog puts `(` on the next line
        # (`module CgraTemplateRTL__...\n(`), whereas sv2v keeps `(` on the same
        # line (`module CgraTemplateRTL__... (`).
        standardized_lines: list[str] = []
        module_ident_re = re.compile(rf"\b{re.escape(module_name)}__[A-Za-z0-9_$]+")
        with design_v.open("r", encoding="utf-8") as fh:
            for line in fh:
                if module_name in line and line.lstrip().startswith("module "):
                    standardized_lines.append(module_ident_re.sub(module_name, line, count=1))
                else:
                    standardized_lines.append(line)
        (v_dir / f"{module_name}.v").write_text("".join(standardized_lines), encoding="utf-8")

    def _write_text_if_changed(dst: Path, content: str) -> None:
        if dst.is_file():
            try:
                if dst.read_text(encoding="utf-8") == content:
                    return
            except OSError:
                pass
        dst.write_text(content, encoding="utf-8")

    def _copy_if_changed(src: Path, dst: Path) -> None:
        src_bytes = src.read_bytes()
        if dst.is_file():
            try:
                if dst.read_bytes() == src_bytes:
                    return
            except OSError:
                pass
        shutil.copyfile(src, dst)

    src_dst_dir = orfs_dir / "designs" / "src" / module_name
    cfg_dst_dir = orfs_dir / "designs" / platform_name / module_name
    src_dst_dir.mkdir(parents=True, exist_ok=True)
    cfg_dst_dir.mkdir(parents=True, exist_ok=True)

    module_v = v_dir / f"{module_name}.v"
    if module_v.is_file():
        _copy_if_changed(module_v, src_dst_dir / f"{module_name}.v")

    _copy_if_changed(Path(constraint_file), cfg_dst_dir / Path(constraint_file).name)
    dst_config = cfg_dst_dir / "config.mk"

    # Update PLATFORM on the first line of config.mk.
    lines = Path(config_file).read_text(encoding="utf-8").splitlines(keepends=True)
    if lines:
        lines[0] = f"export PLATFORM         = {platform_name}\n"
    else:
        lines = [f"export PLATFORM         = {platform_name}\n"]
    # Only clear SYNTH_HDL_FRONTEND when sv2v actually converted the RTL so a
    # missing sv2v binary never strips slang from raw SystemVerilog.
    if sv2v_converted:
        lines = [
            "export SYNTH_HDL_FRONTEND =\n"
            if re.match(r"^\s*(?:export\s+)?SYNTH_HDL_FRONTEND\s*[:?]?=", line)
            else line
            for line in lines
        ]
    _write_text_if_changed(dst_config, "".join(lines))
    return dst_config


def parse_opensta_power(stdout: str) -> Optional[float]:
    """Parses total power (converted from Watts to mW) from OpenSTA `report_power` output."""
    for line in stdout.splitlines():
        m = re.match(
            r"^\s*Total\s+([0-9.eE+-]+)\s+([0-9.eE+-]+)\s+([0-9.eE+-]+)\s+([0-9.eE+-]+)\b",
            line,
        )
        if m:
            try:
                total_watts = float(m.group(4))
                return round(total_watts * 1000.0, 4)
            except ValueError:
                return None
    return None


def run_opensta_power_estimation(
    netlist_path: Union[str, Path],
    liberty_path: Union[str, Path, Sequence[Union[str, Path]]],
    *,
    design_name: str = "CgraTemplateRTL",
    clock_port: str = "clk",
    clock_period_ns: float = 2.0,
    toggle_activity: float = 0.2,
    work_dir: Optional[Union[str, Path]] = None,
) -> Optional[float]:
    """Runs standalone OpenSTA `report_power` on a Yosys gate-level netlist.

    `liberty_path` may be a single `.lib` file or a sequence of `.lib` files
    (e.g. ASAP7 NLDM libraries split across multiple files).
    Returns total logic power in mW, or `None` if `sta` is unavailable or fails.
    """
    sta_bin = shutil.which("sta")
    if not sta_bin:
        candidate = Path("/OpenROAD-flow-scripts/tools/install/OpenROAD/bin/sta")
        if candidate.is_file() and os.access(candidate, os.X_OK):
            sta_bin = str(candidate)
    if not sta_bin:
        return None

    netlist = Path(netlist_path).resolve()
    raw_libs = [liberty_path] if isinstance(liberty_path, (str, Path)) else list(liberty_path)
    liberties = [Path(p).resolve() for p in raw_libs if Path(p).is_file()]
    if not netlist.is_file() or not liberties:
        return None

    run_dir = Path(work_dir).resolve() if work_dir else netlist.parent
    tcl_path = run_dir / "opensta_power.tcl"
    read_lib_cmds = "".join(f'read_liberty "{lib}"\n' for lib in liberties)

    # Convert clock_period_ns into the time_unit declared by the first Liberty
    # library (e.g. ASAP7 declares `time_unit : "1ps"` -> 2 ns == 2000 ps;
    # nangate45 declares `1ns` -> 2 ns == 2.0). Scan line-by-line so long
    # license/comment headers never hide `time_unit`.
    period_in_lib_units: Optional[float] = None
    try:
        with liberties[0].open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                m_unit = re.search(r'time_unit\s*:\s*"(\d+(?:\.\d+)?)\s*(ps|ns|us)"', line)
                if m_unit:
                    scale = float(m_unit.group(1))
                    unit = m_unit.group(2)
                    unit_ns = {"ps": 1e-3, "ns": 1.0, "us": 1e3}[unit] * scale
                    if unit_ns > 0:
                        period_in_lib_units = clock_period_ns / unit_ns
                    break
                if re.match(r"^\s*cell\s*\(", line):
                    break
    except OSError:
        return None
    if period_in_lib_units is None:
        return None

    tcl_path.write_text(
        f"{read_lib_cmds}"
        f'read_verilog "{netlist}"\n'
        f"link_design {design_name}\n"
        f"create_clock -name core_clock -period {period_in_lib_units:g} [get_ports {clock_port}]\n"
        f"set_power_activity -global -activity {toggle_activity}\n"
        "report_power\n"
        "exit\n",
        encoding="utf-8",
    )
    try:
        proc = subprocess.run(
            [sta_bin, "-no_splash", "-exit", str(tcl_path)],
            cwd=str(run_dir),
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return None
    if proc.returncode != 0:
        return None
    return parse_opensta_power(proc.stdout)


def run_openroad_flow(orfs_flow_dir: Union[str, Path], design_config_path: Union[str, Path]) -> subprocess.CompletedProcess:
    """Runs OpenROAD-flow-scripts `make DESIGN_CONFIG=...` with explicit `cwd`."""
    flow_dir = Path(orfs_flow_dir).resolve()
    rel_cfg = os.path.relpath(Path(design_config_path).resolve(), flow_dir)
    return subprocess.run(
        ["make", f"DESIGN_CONFIG=./{rel_cfg}"],
        cwd=str(flow_dir),
        text=True,
        check=False,
    )
