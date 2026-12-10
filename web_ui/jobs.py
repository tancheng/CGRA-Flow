"""Background job runner with live logs, progress tracking, and termination."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from common.arch_yaml import build_neura_arch_dict, dump_yaml
from common.neura_compiler import NeuraCompiler, NeuraCompilerError, NeuraToolchain
from ui.runners import (
    prepare_openroad_files,
    run_cacti_estimation,
)
from web_ui.state import WorkspaceState


@dataclass
class JobRecord:
    id: str
    kind: str
    status: str = "queued"  # queued | running | completed | failed | terminated
    progress: int = 0
    started_at: float = 0.0
    finished_at: float = 0.0
    logs: list[str] = field(default_factory=list)
    result: dict[str, Any] = field(default_factory=dict)
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        elapsed = 0.0
        if self.started_at > 0:
            end = self.finished_at if self.finished_at > 0 else time.time()
            elapsed = round(max(0.0, end - self.started_at), 2)
        return {
            "id": self.id,
            "kind": self.kind,
            "status": self.status,
            "progress": int(self.progress),
            "elapsed_s": elapsed,
            "logs": self.logs[-400:],
            "result": self.result,
            "error": self.error,
        }


class JobManager:
    """Runs one long-running hardware/compiler job at a time with termination support."""

    def __init__(self, state: WorkspaceState):
        self.state = state
        self.repo_root = state.repo_root
        self.build_dir = self.repo_root / "build" / "web_ui"
        self.build_dir.mkdir(parents=True, exist_ok=True)

        self._lock = threading.RLock()
        self._jobs: dict[str, JobRecord] = {}
        self._active_job_id: Optional[str] = None
        self._active_proc: Optional[subprocess.Popen] = None
        self._cancel_requested: bool = False

    def get_job(self, job_id: str) -> Optional[dict[str, Any]]:
        with self._lock:
            rec = self._jobs.get(job_id)
            return rec.to_dict() if rec else None

    def get_current(self) -> Optional[dict[str, Any]]:
        with self._lock:
            if not self._active_job_id:
                return None
            rec = self._jobs.get(self._active_job_id)
            return rec.to_dict() if rec else None

    def list_recent(self, limit: int = 10) -> list[dict[str, Any]]:
        with self._lock:
            items = list(self._jobs.values())[-limit:]
            return [j.to_dict() for j in reversed(items)]

    def terminate_active(self) -> dict[str, Any]:
        with self._lock:
            self._cancel_requested = True
            proc = self._active_proc
            if proc is not None and proc.poll() is None:
                try:
                    proc.terminate()
                except OSError:
                    pass
            if self._active_job_id and self._active_job_id in self._jobs:
                rec = self._jobs[self._active_job_id]
                if rec.status in ("queued", "running"):
                    rec.logs.append("[system] Termination requested by user.")
                    rec.status = "terminated"
                    rec.finished_at = time.time()
                return rec.to_dict()
        return {"status": "idle"}

    def _log(self, rec: JobRecord, line: str) -> None:
        with self._lock:
            rec.logs.append(line)

    def _set_progress(self, rec: JobRecord, pct: int) -> None:
        with self._lock:
            rec.progress = max(0, min(100, int(pct)))

    def _run_subprocess(
        self,
        rec: JobRecord,
        cmd: list[str],
        cwd: Path,
        *,
        on_line: Optional[Callable[[str], None]] = None,
        env_extra: Optional[dict[str, str]] = None,
    ) -> tuple[int, str]:
        env = {**os.environ, "PYTHONUNBUFFERED": "1"}
        if env_extra:
            env.update(env_extra)
        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            env=env,
        )
        with self._lock:
            self._active_proc = proc
        collected: list[str] = []
        try:
            assert proc.stdout is not None
            for raw in proc.stdout:
                line = raw.rstrip("\r\n")
                collected.append(line)
                self._log(rec, line)
                if on_line is not None:
                    on_line(line)
            proc.wait()
        finally:
            with self._lock:
                if self._active_proc is proc:
                    self._active_proc = None
        return proc.returncode or 0, "\n".join(collected)

    def start_job(self, kind: str, runner: Callable[[JobRecord], dict[str, Any]]) -> dict[str, Any]:
        with self._lock:
            if self._active_job_id:
                cur = self._jobs.get(self._active_job_id)
                if cur and cur.status in ("queued", "running"):
                    raise RuntimeError(f"Another job ({cur.kind}) is already running")
            job_id = uuid.uuid4().hex[:12]
            rec = JobRecord(id=job_id, kind=kind, status="running", started_at=time.time())
            self._jobs[job_id] = rec
            self._active_job_id = job_id
            self._cancel_requested = False

        def _worker() -> None:
            try:
                res = runner(rec)
                with self._lock:
                    if rec.status != "terminated":
                        rec.result = res or {}
                        rec.progress = 100
                        rec.status = "completed"
                        rec.finished_at = time.time()
            except Exception as exc:
                with self._lock:
                    if rec.status != "terminated":
                        rec.error = str(exc)
                        rec.logs.append(f"[error] {exc}")
                        rec.status = "failed"
                        rec.finished_at = time.time()

        threading.Thread(target=_worker, daemon=True).start()
        return rec.to_dict()

    # ------------------------------------------------------------------
    # Concrete tool jobs
    # ------------------------------------------------------------------

    def _make_compiler(self) -> NeuraCompiler:
        return NeuraCompiler(NeuraToolchain.discover(repo_root=self.repo_root))

    def compile_app(self, app_path: str) -> dict[str, Any]:
        src = Path(app_path)
        if not src.is_absolute():
            src = (self.repo_root / src).resolve()
        if not src.is_file():
            raise FileNotFoundError(f"C/C++ source file not found: {src}")

        with self.state.lock:
            self.state.app_path = str(src)

        compiler = self._make_compiler()
        work_dir = self.build_dir / "mapping"
        work_dir.mkdir(parents=True, exist_ok=True)
        compiled = compiler.compile_source(src, work_dir)
        with self.state.lock:
            self.state.compiled_ir_path = str(compiled.ir_path)
            self.state.kernels = list(compiled.kernels)
            self.state.selected_kernel = compiled.kernels[0] if compiled.kernels else ""
            self.state.dfg_info = None
            self.state.mapping_result = None
        return {
            "source_path": str(compiled.source_path),
            "ir_path": str(compiled.ir_path),
            "kernels": list(compiled.kernels),
            "selected_kernel": self.state.selected_kernel,
        }

    def extract_dfg(self, kernel_name: str) -> dict[str, Any]:
        with self.state.lock:
            ir_path = self.state.compiled_ir_path
            if kernel_name:
                self.state.selected_kernel = kernel_name
            target_kernel = self.state.selected_kernel
            valid_tiles = len(self.state.selected_cgra.getValidTiles())
        if not ir_path or not Path(ir_path).is_file():
            raise NeuraCompilerError("Compile a C/C++ application first before extracting DFG.")
        if not target_kernel:
            raise NeuraCompilerError("No kernel selected.")

        compiler = self._make_compiler()
        work_dir = self.build_dir / "mapping"
        mlir_path = compiler.extract_kernel_to_mlir(ir_path, target_kernel, work_dir)
        dfg = compiler.generate_dfg(
            mlir_path,
            work_dir,
            kernel_name=target_kernel,
            valid_tile_count=max(valid_tiles, 1),
        )

        svg_text = ""
        if dfg.dot_path and dfg.dot_path.is_file():
            dot_bin = shutil.which("dot")
            if dot_bin:
                proc = subprocess.run(
                    [dot_bin, "-Tsvg", str(dfg.dot_path)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if proc.returncode == 0:
                    svg_text = proc.stdout

        info = {
            "kernel_name": dfg.kernel_name,
            "node_count": int(dfg.node_count),
            "edge_count": int(dfg.edge_count),
            "rec_mii": int(dfg.rec_mii),
            "res_mii": int(dfg.res_mii),
            "dot_path": str(dfg.dot_path) if dfg.dot_path else "",
            "png_path": str(dfg.png_path) if dfg.png_path else "",
            "svg": svg_text,
        }
        with self.state.lock:
            self.state.dfg_info = info
        return info

    def start_map_job(
        self,
        *,
        kernel_name: Optional[str] = None,
        strategy: Optional[str] = None,
        target_cgra_id: Optional[int] = None,
    ) -> dict[str, Any]:
        with self.state.lock:
            if kernel_name:
                self.state.selected_kernel = kernel_name
            if strategy in ("heuristic", "exhaustive"):
                self.state.mapping_strategy = strategy
            if target_cgra_id is not None:
                self.state.target_cgra_id = int(target_cgra_id)

            ir_path = self.state.compiled_ir_path
            app_path = self.state.app_path
            sel_kernel = self.state.selected_kernel
            strat = self.state.mapping_strategy
            cgra_id = self.state.target_cgra_id
            target_cgra = self.state.get_cgra_by_id(cgra_id)
            arch_dict = build_neura_arch_dict(
                target_cgra,
                topology=self.state.topology,
                num_registers=self.state.num_registers,
            )

        def _run(rec: JobRecord) -> dict[str, Any]:
            compiler = self._make_compiler()
            work_dir = self.build_dir / "mapping"
            work_dir.mkdir(parents=True, exist_ok=True)

            cur_ir = ir_path
            cur_kernel = sel_kernel
            if not cur_ir or not Path(cur_ir).is_file():
                if not app_path or not Path(app_path).is_file():
                    raise NeuraCompilerError("Select and compile a C/C++ application first.")
                self._log(rec, f"[compile] Compiling {app_path} ...")
                self._set_progress(rec, 15)
                compiled = compiler.compile_source(app_path, work_dir)
                cur_ir = str(compiled.ir_path)
                cur_kernel = cur_kernel or (compiled.kernels[0] if compiled.kernels else "")
                with self.state.lock:
                    self.state.compiled_ir_path = cur_ir
                    self.state.kernels = list(compiled.kernels)
                    self.state.selected_kernel = cur_kernel

            if not cur_kernel:
                raise NeuraCompilerError("No kernel found to map.")

            self._log(rec, f"[extract] Extracting kernel '{cur_kernel}' to MLIR ...")
            self._set_progress(rec, 25)
            mlir_path = compiler.extract_kernel_to_mlir(cur_ir, cur_kernel, work_dir)

            arch_yaml_path = work_dir / "architecture.yaml"
            dump_yaml(arch_dict, arch_yaml_path)
            self._log(rec, f"[map] Mapping kernel '{cur_kernel}' onto CGRA #{cgra_id} ({strat}) ...")
            self._set_progress(rec, 35)

            t0 = time.time()

            def _on_proc(p: subprocess.Popen) -> None:
                with self._lock:
                    self._active_proc = p

            try:
                res = compiler.map_kernel(
                    mlir_path,
                    arch_yaml_path,
                    work_dir,
                    kernel_name=cur_kernel,
                    strategy=strat,
                    process_callback=_on_proc,
                )
            finally:
                with self._lock:
                    self._active_proc = None

            elapsed = round(time.time() - t0, 2)
            if self._cancel_requested:
                return {"terminated": True}

            if res.stdout:
                for line in res.stdout.splitlines()[-40:]:
                    self._log(rec, line)
            if res.stderr:
                for line in res.stderr.splitlines()[-40:]:
                    self._log(rec, line)

            if not res.success:
                raise NeuraCompilerError(res.error_message or "Neura mapping failed.")

            asm_text = ""
            if res.instructions_asm_path and res.instructions_asm_path.is_file():
                asm_text = res.instructions_asm_path.read_text(encoding="utf-8", errors="replace")

            svg_text = ""
            if res.dfg_dot_path and res.dfg_dot_path.is_file():
                dot_bin = shutil.which("dot")
                if dot_bin:
                    p = subprocess.run([dot_bin, "-Tsvg", str(res.dfg_dot_path)], capture_output=True, text=True, check=False)
                    if p.returncode == 0:
                        svg_text = p.stdout

            out = {
                "success": True,
                "kernel_name": res.kernel_name,
                "compiled_ii": int(res.compiled_ii),
                "rec_mii": int(res.rec_mii),
                "res_mii": int(res.res_mii),
                "dfg_node_count": int(res.dfg_node_count),
                "speedup": float(res.speedup),
                "time_s": elapsed,
                "x_tiles": int(res.x_tiles),
                "y_tiles": int(res.y_tiles),
                "mapping_strategy": res.mapping_strategy,
                "schedule": res.schedule,
                "instructions_asm": asm_text,
                "instructions_yaml_path": str(res.instructions_yaml_path) if res.instructions_yaml_path else "",
                "dfg_svg": svg_text,
                "dfg_png_path": str(res.dfg_png_path) if res.dfg_png_path else "",
            }
            with self.state.lock:
                self.state.mapping_result = out
                if svg_text:
                    self.state.dfg_info = {
                        "kernel_name": res.kernel_name,
                        "node_count": int(res.dfg_node_count),
                        "edge_count": (self.state.dfg_info or {}).get("edge_count", 0),
                        "rec_mii": int(res.rec_mii),
                        "res_mii": int(res.res_mii),
                        "dot_path": str(res.dfg_dot_path) if res.dfg_dot_path else "",
                        "png_path": str(res.dfg_png_path) if res.dfg_png_path else "",
                        "svg": svg_text,
                    }
            self._log(rec, f"[map] Done in {elapsed}s: II={res.compiled_ii}, Speedup={res.speedup}x")
            return out

        return self.start_job("map", _run)

    def start_rtl_test_job(self) -> dict[str, Any]:
        def _run(rec: JobRecord) -> dict[str, Any]:
            work_dir = self.repo_root / "build"
            work_dir.mkdir(parents=True, exist_ok=True)
            pytest_bin = shutil.which("pytest") or str(Path(sys.executable).parent / "pytest")
            cmd = [
                pytest_bin,
                str(self.repo_root / "VectorCGRA" / "cgra" / "test"),
                str(self.repo_root / "VectorCGRA" / "multi_cgra" / "test" / "MeshMultiCgraTemplateRTL_test.py"),
                "--tb=short",
                "-v",
            ]
            self._log(rec, f"[rtl_test] Running: {' '.join(cmd)}")
            import re

            pct_re = re.compile(r"\[\s*(\d+)\s*%\]")
            failed = 0

            def _on_line(line: str) -> None:
                nonlocal failed
                m = pct_re.search(line)
                if m:
                    self._set_progress(rec, int(m.group(1)))
                if ".py" in line and ("FAILED" in line or "ERROR" in line):
                    failed += 1

            rc, _ = self._run_subprocess(rec, cmd, work_dir, on_line=_on_line)
            if self._cancel_requested:
                return {"terminated": True}
            if rc != 0:
                raise RuntimeError(f"RTL tests exited with code {rc} ({failed} failures).")
            return {"returncode": rc, "failed_count": failed}

        return self.start_job("rtl_test", _run)

    def start_verilog_job(self) -> dict[str, Any]:
        with self.state.lock:
            err = self.state.selected_cgra.getErrorMessage()
            if err:
                raise ValueError(err)
            arch_yaml_text = self.state.build_vector_arch_yaml()

        def _run(rec: JobRecord) -> dict[str, Any]:
            build_dir = self.repo_root / "build"
            verilog_dir = build_dir / "verilog"
            if verilog_dir.exists():
                shutil.rmtree(verilog_dir)
            verilog_dir.mkdir(parents=True, exist_ok=True)

            arch_path = build_dir / "arch.yaml"
            arch_path.write_text(arch_yaml_text, encoding="utf-8")
            self._log(rec, f"[verilog] Wrote {arch_path}")
            self._set_progress(rec, 15)

            helper = (
                "import sys; "
                f"sys.path.insert(0, {str(self.repo_root)!r}); "
                "from VectorCGRA.multi_cgra.test.MeshMultiCgraTemplateRTL_test import "
                "test_mesh_multi_cgra_universal, test_simplified_multi_cgra; "
                "opts = {'test_verilog': 'zeros', 'test_yosys_verilog': '', "
                "'dump_textwave': False, 'dump_vcd': False, 'dump_vtb': False, 'max_cycles': None}; "
                f"test_mesh_multi_cgra_universal(opts, {str(arch_path)!r}); "
                f"test_simplified_multi_cgra(opts, {str(arch_path)!r})"
            )
            rc, _ = self._run_subprocess(rec, [sys.executable, "-c", helper], verilog_dir)
            if self._cancel_requested:
                return {"terminated": True}
            if rc != 0:
                raise RuntimeError(f"Verilog generation failed (rc={rc}).")

            self._set_progress(rec, 85)
            pickled = verilog_dir / "CgraTemplateRTL__provided__pickled.v"
            if pickled.is_file():
                shutil.copy2(pickled, verilog_dir / "design.v")

            found_file: Optional[Path] = None
            for p in sorted(verilog_dir.glob("MeshMultiCgraTemplateRTL__*.v")):
                found_file = p
                break
            if found_file is None and (verilog_dir / "design.v").is_file():
                found_file = verilog_dir / "design.v"
            if found_file is None:
                raise RuntimeError("No generated Verilog file found in build/verilog.")

            code = found_file.read_text(encoding="utf-8", errors="replace")
            with self.state.lock:
                self.state.verilog_code = code
                self.state.verilog_file = str(found_file)
            self._log(rec, f"[verilog] Generated {found_file.name} ({len(code)} bytes)")
            return {"verilog_file": str(found_file), "verilog_code": code, "size_bytes": len(code)}

        return self.start_job("verilog", _run)

    def start_synthesize_job(self) -> dict[str, Any]:
        with self.state.lock:
            cgra = self.state.selected_cgra
            spm_kb = int(cgra.dataMemSize)
            read_ports = max(1, int(cgra.dataSPM.getNumOfValidReadPorts()))
            write_ports = max(1, int(cgra.dataSPM.getNumOfValidWritePorts()))
            arch_yaml_text = self.state.build_vector_arch_yaml()

        def _run(rec: JobRecord) -> dict[str, Any]:
            t0 = time.time()
            build_dir = self.repo_root / "build"
            verilog_dir = build_dir / "verilog"
            verilog_dir.mkdir(parents=True, exist_ok=True)
            (build_dir / "customized_arch.yaml").write_text(arch_yaml_text, encoding="utf-8")

            self._log(rec, f"[cacti] Estimating SPM ({spm_kb} KB, {read_ports}R/{write_ports}W) ...")
            self._set_progress(rec, 15)
            cacti_res = run_cacti_estimation(
                self.repo_root,
                spm_size_kb=spm_kb,
                read_ports=read_ports,
                write_ports=write_ports,
            )
            spm_power = round(cacti_res.spm_power_mw, 4) if cacti_res else None
            spm_area = round(cacti_res.spm_area_mm2, 6) if cacti_res else None
            if cacti_res:
                self._log(rec, f"[cacti] SPM Area={spm_area} mm^2, Power={spm_power} mW")
            else:
                self._log(rec, "[cacti] Warning: Cacti returned no power/area data.")

            self._set_progress(rec, 35)
            design_v = verilog_dir / "design.v"
            tile_area: Optional[float] = None
            if design_v.is_file():
                sv2v_bin = self.repo_root / "tools" / "sv2v" / "bin" / "sv2v"
                sv2v_out = verilog_dir / "design_sv2v.v"
                if sv2v_bin.is_file():
                    self._log(rec, "[sv2v] Converting SystemVerilog to Verilog ...")
                    proc = subprocess.run([str(sv2v_bin), str(design_v)], capture_output=True, text=True, check=False)
                    if proc.returncode == 0 and proc.stdout:
                        text = proc.stdout
                        import re
                        text = re.sub(r"CgraTemplateRTL__.*", "CgraTemplateRTL (", text)
                        sv2v_out.write_text(text, encoding="utf-8")
                self._set_progress(rec, 50)

                mflowgen_rtl = self.repo_root / "tools" / "mflowgen" / "designs" / "cgra" / "rtl" / "outputs" / "design.v"
                if sv2v_out.is_file() and mflowgen_rtl.parent.is_dir():
                    shutil.copy2(sv2v_out, mflowgen_rtl)
                    mf_build = self.repo_root / "tools" / "mflowgen" / "build"
                    if mf_build.exists():
                        shutil.rmtree(mf_build)
                    mf_build.mkdir(parents=True, exist_ok=True)
                    mflowgen_bin = shutil.which("mflowgen") or str(Path(sys.executable).parent / "mflowgen")
                    self._log(rec, "[mflowgen] Running mflowgen & Yosys synthesis ...")
                    rc, _ = self._run_subprocess(rec, [mflowgen_bin, "run", "--design", "../designs/cgra"], mf_build)
                    if rc == 0 and not self._cancel_requested:
                        self._set_progress(rec, 65)
                        rc, _ = self._run_subprocess(rec, ["make", "2"], mf_build)
                    if rc == 0 and not self._cancel_requested:
                        self._set_progress(rec, 80)
                        rc, _ = self._run_subprocess(rec, ["make", "3"], mf_build)
                    stats_file = mf_build / "3-open-yosys-synthesis" / "stats.txt"
                    if stats_file.is_file():
                        for line in stats_file.read_text(encoding="utf-8", errors="replace").splitlines():
                            if "Chip area for module " in line:
                                try:
                                    tile_area = round(float(line.split(": ")[1]) / 1_000_000.0, 4)
                                except (IndexError, ValueError):
                                    pass
                                break
            else:
                self._log(rec, "[yosys] build/verilog/design.v not found; generate Verilog first for Yosys tile area.")

            elapsed = round(time.time() - t0, 2)
            out = {
                "spm_power_mw": spm_power,
                "spm_area_mm2": spm_area,
                "tile_area_mm2": tile_area,
                "tile_power_mw": None,
                "time_s": elapsed,
            }
            with self.state.lock:
                self.state.synthesis_result = out
            return out

        return self.start_job("synthesize", _run)

    def start_layout_job(
        self,
        *,
        platform: Optional[str] = None,
        constraint_file: Optional[str] = None,
        config_file: Optional[str] = None,
    ) -> dict[str, Any]:
        with self.state.lock:
            if platform:
                self.state.layout_platform = platform
            if constraint_file:
                self.state.constraint_file = constraint_file
            if config_file:
                self.state.config_file = config_file
            plat = self.state.layout_platform
            sdc = self.state.constraint_file
            mk = self.state.config_file

        if not sdc or not Path(sdc).is_file():
            raise FileNotFoundError(f"constraint.sdc not found: {sdc}")
        if not mk or not Path(mk).is_file():
            raise FileNotFoundError(f"config.mk not found: {mk}")

        def _run(rec: JobRecord) -> dict[str, Any]:
            module_name = "CgraTemplateRTL"
            orfs_flow = self.repo_root / "tools" / "OpenROAD-flow-scripts" / "flow"
            layout_img = orfs_flow / "reports" / plat / module_name / "base" / "final_all.webp"

            self._log(rec, f"[layout] Preparing OpenROAD files for platform '{plat}' ...")
            self._set_progress(rec, 15)
            cfg_path = prepare_openroad_files(
                self.repo_root,
                platform_name=plat,
                constraint_file=sdc,
                config_file=mk,
                module_name=module_name,
                orfs_flow_dir=orfs_flow,
            )
            rel_cfg = os.path.relpath(cfg_path, orfs_flow)
            self._log(rec, f"[layout] Running make DESIGN_CONFIG=./{rel_cfg} ...")
            self._set_progress(rec, 30)
            rc, _ = self._run_subprocess(rec, ["make", f"DESIGN_CONFIG=./{rel_cfg}"], orfs_flow)
            if self._cancel_requested:
                return {"terminated": True}
            if rc != 0:
                raise RuntimeError(f"OpenROAD flow failed (rc={rc}).")

            img_str = str(layout_img) if layout_img.is_file() else ""
            with self.state.lock:
                self.state.layout_image_path = img_str
            return {"platform": plat, "image_path": img_str}

        return self.start_job("layout", _run)
