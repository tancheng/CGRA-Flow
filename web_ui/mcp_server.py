"""Zero-dependency MCP (Model Context Protocol) server for CGRA-Flow.

Exposes CGRA-Flow's 5-stage hardware/software co-design backend (`PortalBackend`)
to external AI models and agents (e.g., Gemini, OpenAI, Antigravity, Claude Code,
Codex, Cursor) over two transports:

1. **Streamable HTTP** — mounted at ``POST /mcp`` on the existing local Web UI
   server (``http://127.0.0.1:8080/mcp``), sharing the exact same live
   ``PortalBackend`` state so changes made by an external agent appear live in
   the Web UI.
2. **Stdio** — run headless via ``python -m web_ui.mcp_server --stdio``, or
   bridge a stdio-only client to a running HTTP server via
   ``python -m web_ui.mcp_server --url http://127.0.0.1:8080/mcp``.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from collections import Counter
from pathlib import Path
from typing import Any, Callable, Optional

from common.constants import fuTypeList
from common.portal_arch import (
    UI_FU_TO_NEURA,
    portal_arch_to_neura_yaml,
    portal_arch_to_vector_cgra_yaml,
)
from web_ui.portal_backend import (
    BENCHMARK_SOURCES,
    PortalBackend,
    _get_project_arch,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
MCP_PROTOCOL_VERSION = "2025-03-26"
SERVER_INFO = {"name": "cgra-flow", "version": "1.0.0"}

HARDWARE_JOB_STAGES = {
    "verilog-generation": {
        "typical_duration": "30s - 3m",
        "note": "Translates the project's VectorCGRA architecture into SystemVerilog via PyMTL3.",
    },
    "run_tests": {
        "typical_duration": "1m - 5m",
        "note": "Runs the VectorCGRA pytest verification suite.",
    },
    "synthesis": {
        "typical_duration": "5m - 30m",
        "note": "Runs CACTI SPM estimation + ORFS Yosys synthesis + OpenSTA tile power estimation.",
    },
    "layout": {
        "typical_duration": "7h - 40h (2x2+ routing may need ~100GB RAM)",
        "note": "Runs full OpenROAD-flow-scripts RTL-to-Layout. Only submit for final Pareto candidates.",
    },
}


def _classify_mapping_bottleneck(bench_res: dict[str, Any]) -> dict[str, str]:
    """Classifies a Neura mapping result into an actionable HW/SW co-design diagnosis."""
    if bench_res.get("status") != "success":
        err = str(bench_res.get("error") or "Mapping failed")
        return {
            "classification": "mapping_failed",
            "hint": (
                "Mapping failed. Check whether required FU types (e.g., mul/fadd/mem/phi/loop_control) "
                "or PEConnections were over-pruned, or whether the kernel DFG exceeds config memory / routing capacity. "
                f"Error: {err}"
            ),
        }

    ii = int(bench_res.get("compiled_ii") or 0)
    rec = int(bench_res.get("rec_mii") or 0)
    res = int(bench_res.get("res_mii") or 0)
    lower_bound = max(rec, res)

    if ii <= 1:
        return {
            "classification": "optimal_ii_1",
            "hint": (
                "Achieved II=1 (maximum throughput). Next step: prune unused FUs or redundant PEConnections "
                "to reduce tileArea/tilePower while preserving II=1."
            ),
        }
    if ii == rec and rec > res:
        return {
            "classification": "recurrence_bound",
            "hint": (
                f"Recurrence-bound (compiled_ii={ii} == rec_mii={rec} > res_mii={res}). "
                "Adding more PEs/FUs will NOT lower II. Modify the software kernel (e.g., loop unrolling, "
                "tree reduction, or breaking loop-carried dependencies) via custom_kernel."
            ),
        }
    if ii == res and res >= rec:
        return {
            "classification": "resource_bound",
            "hint": (
                f"Resource-bound (compiled_ii={ii} == res_mii={res} >= rec_mii={rec}). "
                "Inspect per-FU usage with inspect_mapping_diagnostics and add only the bottleneck FU type "
                "(e.g., mul, fadd, mem) or scale PE count."
            ),
        }
    if ii > lower_bound:
        return {
            "classification": "routing_or_register_bound",
            "hint": (
                f"Routing/register-bound (compiled_ii={ii} > max(rec_mii={rec}, res_mii={res})). "
                "Re-enable pruned PEConnections, increase topology connectivity (e.g., KingMesh/Mesh), "
                "or simplify kernel live ranges."
            ),
        }
    return {
        "classification": "balanced",
        "hint": f"Balanced schedule at compiled_ii={ii} (rec_mii={rec}, res_mii={res}).",
    }


_DIRECTION_OFFSETS: dict[str, tuple[int, int, str]] = {
    "n": (0, 1, "s"),
    "ne": (1, 1, "sw"),
    "e": (1, 0, "w"),
    "se": (1, -1, "nw"),
    "s": (0, -1, "n"),
    "sw": (-1, -1, "ne"),
    "w": (-1, 0, "e"),
    "nw": (-1, 1, "se"),
}


def _ensure_ui_pe_connections(wrapped: dict[str, Any]) -> dict[str, Any]:
    """Populates `PEConnections` from `intraTopology` when omitted/empty so the Web UI renders tile links."""
    arch = wrapped.get("architecture")
    if not isinstance(arch, dict):
        return wrapped
    cgras = arch.get("CGRAs")
    if not isinstance(cgras, list) or not cgras:
        return wrapped

    existing = arch.get("PEConnections")
    if isinstance(existing, list) and len(existing) > 0:
        return wrapped

    connections: list[dict[str, Any]] = []
    for cgra in cgras:
        if not isinstance(cgra, dict):
            continue
        cx = int(cgra.get("x", 0))
        cy = int(cgra.get("y", 0))
        cgra.setdefault("id", f"cgra-{cx}-{cy}")
        pes = cgra.get("PEs") or []
        if not isinstance(pes, list) or not pes:
            continue

        topo = str(cgra.get("intraTopology") or arch.get("intraTopology") or "Mesh").lower()
        dirs = ("n", "ne", "e", "se", "s", "sw", "w", "nw") if "king" in topo else ("n", "e", "s", "w")

        coord_to_id: dict[tuple[int, int], str] = {}
        for pe in pes:
            if not isinstance(pe, dict) or pe.get("disabled") is True:
                continue
            px, py = int(pe.get("x", 0)), int(pe.get("y", 0))
            pe_id = str(pe.get("id") or f"pe-{cx}-{cy}-{py}-{px}")
            pe["id"] = pe_id
            coord_to_id[(px, py)] = pe_id

        seen_pairs: set[tuple[str, str]] = set()
        for (px, py), src_id in sorted(coord_to_id.items()):
            for d in dirs:
                dx, dy, opp = _DIRECTION_OFFSETS[d]
                dst_id = coord_to_id.get((px + dx, py + dy))
                if not dst_id or dst_id == src_id:
                    continue
                pair = (src_id, dst_id) if src_id < dst_id else (dst_id, src_id)
                if pair in seen_pairs:
                    continue
                seen_pairs.add(pair)
                connections.append(
                    {
                        "id": f"{src_id}:{d}->{dst_id}:{opp}",
                        "source": {"peId": src_id, "direction": d},
                        "destination": {"peId": dst_id, "direction": opp},
                        "bidirectional": True,
                    }
                )

    if connections:
        arch["PEConnections"] = connections
    return wrapped


def _summarize_architecture(arch_wrapper: dict[str, Any]) -> dict[str, Any]:
    """Produces a compact summary of a Portal architecture JSON object."""
    arch = arch_wrapper.get("architecture", arch_wrapper) if isinstance(arch_wrapper, dict) else {}
    if not isinstance(arch, dict) or not arch:
        return {"configured": False}
    cgras = arch.get("CGRAs") or []
    first = cgras[0] if cgras and isinstance(cgras[0], dict) else {}
    return {
        "configured": True,
        "name": arch.get("name"),
        "multiCgraRows": arch.get("multiCgraRows"),
        "multiCgraColumns": arch.get("multiCgraColumns"),
        "perCgraRows": first.get("perCgraRows") or arch.get("perCgraRows"),
        "perCgraColumns": first.get("perCgraColumns") or arch.get("perCgraColumns"),
        "dataBitwidth": arch.get("dataBitwidth"),
        "vectorLanes": arch.get("vectorLanes"),
        "totalSramKb": arch.get("totalSramKb"),
        "intraTopology": first.get("intraTopology") or arch.get("intraTopology"),
        "interTopology": arch.get("interTopology"),
    }


def _summarize_dfg_json(dfg_obj: Any) -> dict[str, Any]:
    """Extracts compact node/edge counts and opcode histogram from Graphviz -Tjson DFG output."""
    if not isinstance(dfg_obj, dict):
        return {}
    objects = dfg_obj.get("objects") or []
    edges = dfg_obj.get("edges") or []
    op_hist: Counter[str] = Counter()
    for obj in objects:
        if not isinstance(obj, dict):
            continue
        label = str(obj.get("label") or obj.get("name") or "").strip()
        if not label:
            continue
        # Extract leading opcode token (e.g. "neura.mul", "add", "phi")
        first_line = label.splitlines()[0].strip()
        token = first_line.split("(")[0].split()[0].strip("{}<>| ")
        if token:
            op_hist[token] += 1
    return {
        "node_count": len(objects),
        "edge_count": len(edges),
        "top_opcodes": dict(op_hist.most_common(15)),
    }


def _summarize_instructions_json(inst_obj: Any) -> dict[str, Any]:
    """Extracts active tile counts and opcode usage from Neura instructions JSON."""
    if not isinstance(inst_obj, dict):
        return {}
    op_hist: Counter[str] = Counter()
    tile_inst_counts: dict[str, int] = {}

    def _walk(node: Any, tile_key: Optional[str] = None) -> None:
        if isinstance(node, dict):
            cur_tile = tile_key
            if "column" in node and "row" in node:
                cur_tile = f"({node.get('column')},{node.get('row')})"
            elif "tile_x" in node and "tile_y" in node:
                cur_tile = f"({node.get('tile_x')},{node.get('tile_y')})"
            elif "x" in node and "y" in node and ("entries" in node or "instructions" in node or "operations" in node):
                cur_tile = f"({node.get('x')},{node.get('y')})"
            opcode = node.get("opcode") or node.get("op")
            if isinstance(opcode, str) and opcode.strip():
                op_hist[opcode.strip()] += 1
                if cur_tile:
                    tile_inst_counts[cur_tile] = tile_inst_counts.get(cur_tile, 0) + 1
            for v in node.values():
                _walk(v, cur_tile)
        elif isinstance(node, list):
            for item in node:
                _walk(item, tile_key)

    _walk(inst_obj)
    return {
        "active_tile_count": len(tile_inst_counts),
        "instructions_per_tile": tile_inst_counts,
        "opcode_histogram": dict(op_hist.most_common(20)),
    }


def _strip_storage_prefix(public_url: str) -> Optional[tuple[str, str]]:
    """Converts `/api/storage/<bucket>/<rel_path>` to `(bucket, rel_path)`."""
    prefix = "/api/storage/"
    if not isinstance(public_url, str) or not public_url.startswith(prefix):
        return None
    rest = public_url[len(prefix) :]
    parts = rest.split("/", 1)
    if len(parts) != 2:
        return None
    return parts[0], parts[1]


class CGRAFlowMCPServer:
    """Stateless JSON-RPC 2.0 MCP server wrapping a `PortalBackend` instance."""

    def __init__(self, portal: PortalBackend):
        self.portal = portal
        self._tool_specs: list[dict[str, Any]] = self._build_tool_specs()
        self._tool_handlers: dict[str, Callable[[dict[str, Any]], Any]] = {
            "list_projects": self._tool_list_projects,
            "get_project": self._tool_get_project,
            "update_architecture": self._tool_update_architecture,
            "run_mapping": self._tool_run_mapping,
            "inspect_mapping_diagnostics": self._tool_inspect_mapping_diagnostics,
            "submit_hardware_job": self._tool_submit_hardware_job,
            "get_job_status": self._tool_get_job_status,
            "compare_experiments": self._tool_compare_experiments,
            "read_artifact": self._tool_read_artifact,
        }

    # ------------------------------------------------------------------
    # JSON-RPC 2.0 / MCP protocol dispatch
    # ------------------------------------------------------------------
    def handle_message(self, msg: Any) -> Optional[dict[str, Any]]:
        """Handles a single JSON-RPC 2.0 request or notification.

        Returns a JSON-RPC response dict, or ``None`` for notifications.
        """
        if not isinstance(msg, dict):
            return self._jsonrpc_error(None, -32600, "Invalid Request: expected JSON object.")

        req_id = msg.get("id")
        method = msg.get("method")
        params = msg.get("params") or {}

        if not isinstance(method, str):
            return self._jsonrpc_error(req_id, -32600, "Invalid Request: missing string 'method'.")

        # Notifications have no `id` and expect no JSON-RPC response.
        if req_id is None and method.startswith("notifications/"):
            return None

        try:
            if method == "initialize":
                result: Any = {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "capabilities": {
                        "tools": {"listChanged": False},
                        "resources": {"subscribe": False, "listChanged": False},
                    },
                    "serverInfo": SERVER_INFO,
                    "instructions": (
                        "CGRA-Flow hardware/software co-design server. "
                        "Use run_mapping + inspect_mapping_diagnostics for fast II/bottleneck iteration, "
                        "then submit_hardware_job (verilog-generation -> run_tests -> synthesis) on top Pareto candidates. "
                        "Never run layout in an inner search loop."
                    ),
                }
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": self._tool_specs}
            elif method == "tools/call":
                result = self._handle_tool_call(params)
            elif method == "resources/list":
                result = {
                    "resources": [
                        {
                            "uri": "cgra-flow://capabilities",
                            "name": "CGRA-Flow Capabilities",
                            "description": "Supported FU types, UI FU aliases, built-in benchmarks, and hardware job stages.",
                            "mimeType": "application/json",
                        },
                        {
                            "uri": "cgra-flow://projects",
                            "name": "CGRA-Flow Projects",
                            "description": "All projects currently stored in the local CGRA-Flow workspace.",
                            "mimeType": "application/json",
                        },
                    ]
                }
            elif method == "resources/read":
                result = self._handle_resource_read(params)
            else:
                return self._jsonrpc_error(req_id, -32601, f"Method not found: {method}")
        except ValueError as exc:
            return self._jsonrpc_error(req_id, -32602, str(exc))
        except Exception as exc:
            return self._jsonrpc_error(req_id, -32603, f"Internal error: {exc}")

        if req_id is None:
            return None
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    @staticmethod
    def _jsonrpc_error(req_id: Any, code: int, message: str) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}

    def _handle_tool_call(self, params: Any) -> dict[str, Any]:
        if not isinstance(params, dict):
            raise ValueError("tools/call params must be an object.")
        name = params.get("name")
        arguments = params.get("arguments") or {}
        if not isinstance(name, str) or name not in self._tool_handlers:
            raise ValueError(f"Unknown tool: {name}")
        if not isinstance(arguments, dict):
            raise ValueError("Tool arguments must be a JSON object.")

        try:
            payload = self._tool_handlers[name](arguments)
            return {
                "content": [{"type": "text", "text": json.dumps(payload, indent=2)}],
                "structuredContent": payload if isinstance(payload, dict) else {"result": payload},
                "isError": False,
            }
        except Exception as exc:
            err_payload = {"error": str(exc)}
            return {
                "content": [{"type": "text", "text": json.dumps(err_payload, indent=2)}],
                "structuredContent": err_payload,
                "isError": True,
            }

    def _handle_resource_read(self, params: Any) -> dict[str, Any]:
        if not isinstance(params, dict) or not isinstance(params.get("uri"), str):
            raise ValueError("resources/read requires a string 'uri'.")
        uri = params["uri"]
        if uri == "cgra-flow://capabilities":
            payload = {
                "fu_types": list(fuTypeList),
                "ui_fu_aliases": UI_FU_TO_NEURA,
                "builtin_benchmarks": sorted(BENCHMARK_SOURCES.keys()),
                "hardware_job_stages": HARDWARE_JOB_STAGES,
            }
        elif uri == "cgra-flow://projects":
            payload = self._tool_list_projects({})
        else:
            raise ValueError(f"Unknown resource URI: {uri}")
        return {
            "contents": [
                {
                    "uri": uri,
                    "mimeType": "application/json",
                    "text": json.dumps(payload, indent=2),
                }
            ]
        }

    # ------------------------------------------------------------------
    # Tool implementations
    # ------------------------------------------------------------------
    def _tool_list_projects(self, _args: dict[str, Any]) -> dict[str, Any]:
        rows = self.portal.query(
            {"table": "projects", "op": "select", "orderBy": {"col": "updated_at", "ascending": False}}
        )
        items = []
        for row in rows:
            arch = _get_project_arch(row)
            items.append(
                {
                    "id": row.get("id"),
                    "name": row.get("name"),
                    "updated_at": row.get("updated_at"),
                    "architecture_summary": _summarize_architecture(arch),
                }
            )
        return {"projects": items, "count": len(items)}

    def _tool_get_project(self, args: dict[str, Any]) -> dict[str, Any]:
        project_id = str(args.get("project_id") or "local-default")
        proj = self.portal.query(
            {
                "table": "projects",
                "op": "select",
                "filters": [{"op": "eq", "col": "id", "val": project_id}],
                "single": True,
            }
        )
        arch = _get_project_arch(proj)
        return {
            "project": {
                "id": proj.get("id"),
                "name": proj.get("name"),
                "created_at": proj.get("created_at"),
                "updated_at": proj.get("updated_at"),
                "data": proj.get("data"),
            },
            "architecture_summary": _summarize_architecture(arch),
            "supported_fu_types": list(fuTypeList),
            "builtin_benchmarks": sorted(BENCHMARK_SOURCES.keys()),
        }

    def _tool_update_architecture(self, args: dict[str, Any]) -> dict[str, Any]:
        project_id = str(args.get("project_id") or "local-default")
        arch_input = args.get("architecture")
        validate_only = bool(args.get("validate_only", False))
        new_name = args.get("name")

        if not isinstance(arch_input, dict) or not arch_input:
            raise ValueError("'architecture' must be a non-empty JSON object.")

        # Normalize to Portal canonical wrapper `{"architecture": {...}}` and populate UI links if omitted.
        wrapped = json.loads(json.dumps(arch_input if "architecture" in arch_input else {"architecture": arch_input}))
        wrapped = _ensure_ui_pe_connections(wrapped)

        # Validate against BOTH Neura compiler and VectorCGRA RTL schemas up front.
        neura_yaml = portal_arch_to_neura_yaml(wrapped)
        vector_cgra_yaml = portal_arch_to_vector_cgra_yaml(wrapped)

        saved = False
        if not validate_only:
            existing = self.portal.query(
                {
                    "table": "projects",
                    "op": "select",
                    "filters": [{"op": "eq", "col": "id", "val": project_id}],
                    "maybeSingle": True,
                }
            )
            if existing is None:
                insert_payload: dict[str, Any] = {
                    "id": project_id,
                    "name": str(new_name or f"CGRA Project {project_id}"),
                    "data": wrapped,
                }
                self.portal.query({"table": "projects", "op": "insert", "payload": insert_payload, "single": True})
            else:
                update_payload: dict[str, Any] = {"data": wrapped}
                if isinstance(new_name, str) and new_name.strip():
                    update_payload["name"] = new_name.strip()
                self.portal.query(
                    {
                        "table": "projects",
                        "op": "update",
                        "filters": [{"op": "eq", "col": "id", "val": project_id}],
                        "payload": update_payload,
                        "single": True,
                    }
                )
            saved = True

        return {
            "project_id": project_id,
            "valid": True,
            "saved": saved,
            "architecture_summary": _summarize_architecture(wrapped),
            "neura_yaml_preview": neura_yaml,
            "vector_cgra_yaml_preview": vector_cgra_yaml,
        }

    def _tool_run_mapping(self, args: dict[str, Any]) -> dict[str, Any]:
        project_id = str(args.get("project_id") or "local-default")
        benchmarks = args.get("benchmarks")
        custom_kernel = args.get("custom_kernel")
        wait = bool(args.get("wait", True))
        timeout_seconds = max(1, min(int(args.get("timeout_seconds", 120)), 1800))

        if custom_kernel is not None:
            if not isinstance(custom_kernel, dict) or not custom_kernel.get("content"):
                raise ValueError("custom_kernel must be an object with 'name', 'ext', and 'content'.")
            kname = str(custom_kernel.get("name") or "custom_kernel")
            if not benchmarks:
                benchmarks = [kname]
        elif not benchmarks:
            benchmarks = ["fir"]

        if not isinstance(benchmarks, list) or not all(isinstance(b, str) for b in benchmarks):
            raise ValueError("'benchmarks' must be a list of benchmark name strings.")

        job_info: dict[str, Any] = {"benchmarks": benchmarks}
        if custom_kernel is not None:
            job_info["custom_kernel"] = custom_kernel

        job = self.portal.query(
            {
                "table": "jobs",
                "op": "insert",
                "payload": {"project_id": project_id, "type": "mapping", "info": job_info},
                "single": True,
            }
        )
        job_id = str(job["id"])

        if not wait:
            return {"job_id": job_id, "project_id": project_id, "status": job.get("status", "queued")}

        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            cur = self._fetch_job(job_id)
            if cur.get("status") in ("success", "failed"):
                return self._format_mapping_response(cur)
            time.sleep(0.25)

        cur = self._fetch_job(job_id)
        return {
            "job_id": job_id,
            "project_id": project_id,
            "status": cur.get("status", "running"),
            "timed_out_waiting": True,
            "hint": "Mapping is still running in the background. Poll with get_job_status(job_id).",
        }

    def _tool_inspect_mapping_diagnostics(self, args: dict[str, Any]) -> dict[str, Any]:
        job_id = str(args.get("job_id") or "").strip()
        if not job_id:
            raise ValueError("'job_id' is required.")
        job = self._fetch_job(job_id)
        if job.get("type") != "mapping":
            raise ValueError(f"Job '{job_id}' is type '{job.get('type')}', expected 'mapping'.")

        benches = (job.get("info") or {}).get("benchmarks") or {}
        if not isinstance(benches, dict) or not benches:
            return {"job_id": job_id, "status": job.get("status"), "error": job.get("error_message")}

        bench_name = args.get("benchmark") or next(iter(benches.keys()))
        if bench_name not in benches:
            raise ValueError(f"Benchmark '{bench_name}' not found in job '{job_id}'. Available: {list(benches.keys())}")

        bres = benches[bench_name]
        diagnosis = _classify_mapping_bottleneck(bres)
        dfg_summary: dict[str, Any] = {}
        inst_summary: dict[str, Any] = {}

        for gf in bres.get("graph_files") or []:
            loc = _strip_storage_prefix(gf.get("publicUrl", ""))
            if loc:
                path = self.portal.resolve_storage_file(loc[0], loc[1])
                if path and path.is_file():
                    try:
                        dfg_summary = _summarize_dfg_json(json.loads(path.read_text(encoding="utf-8", errors="replace")))
                    except Exception:
                        pass
                    break

        inst_file = bres.get("instruction_file")
        if isinstance(inst_file, dict):
            loc = _strip_storage_prefix(inst_file.get("publicUrl", ""))
            if loc:
                path = self.portal.resolve_storage_file(loc[0], loc[1])
                if path and path.is_file():
                    try:
                        inst_summary = _summarize_instructions_json(
                            json.loads(path.read_text(encoding="utf-8", errors="replace"))
                        )
                    except Exception:
                        pass

        return {
            "job_id": job_id,
            "benchmark": bench_name,
            "status": bres.get("status"),
            "compiled_ii": bres.get("compiled_ii"),
            "rec_mii": bres.get("rec_mii"),
            "res_mii": bres.get("res_mii"),
            "execution_time_ms": bres.get("execution_time_ms"),
            "error": bres.get("error"),
            "diagnosis": diagnosis,
            "dfg_summary": dfg_summary,
            "instruction_summary": inst_summary,
        }

    def _tool_submit_hardware_job(self, args: dict[str, Any]) -> dict[str, Any]:
        project_id = str(args.get("project_id") or "local-default")
        stage = str(args.get("stage") or "").strip()
        options = args.get("options") or {}
        if stage not in HARDWARE_JOB_STAGES:
            raise ValueError(f"Invalid stage '{stage}'. Must be one of: {sorted(HARDWARE_JOB_STAGES.keys())}")
        if not isinstance(options, dict):
            raise ValueError("'options' must be a JSON object.")

        job = self.portal.query(
            {
                "table": "jobs",
                "op": "insert",
                "payload": {"project_id": project_id, "type": stage, "info": dict(options)},
                "single": True,
            }
        )
        meta = HARDWARE_JOB_STAGES[stage]
        return {
            "job_id": job["id"],
            "project_id": project_id,
            "stage": stage,
            "status": job.get("status", "queued"),
            "typical_duration": meta["typical_duration"],
            "note": meta["note"],
            "next_step": "Poll progress with get_job_status(job_id).",
        }

    def _tool_get_job_status(self, args: dict[str, Any]) -> dict[str, Any]:
        job_id = args.get("job_id")
        if job_id:
            job = self._fetch_job(str(job_id))
            if job.get("type") == "mapping" and job.get("status") in ("success", "failed"):
                return self._format_mapping_response(job)
            return {
                "job_id": job.get("id"),
                "project_id": job.get("project_id"),
                "type": job.get("type"),
                "status": job.get("status"),
                "error_message": job.get("error_message"),
                "created_at": job.get("created_at"),
                "updated_at": job.get("updated_at"),
                "completed_at": job.get("completed_at"),
                "info": job.get("info") or {},
            }

        project_id = args.get("project_id")
        limit = max(1, min(int(args.get("limit", 10)), 100))
        filters = [{"op": "eq", "col": "project_id", "val": str(project_id)}] if project_id else []
        rows = self.portal.query(
            {
                "table": "jobs",
                "op": "select",
                "filters": filters,
                "orderBy": {"col": "created_at", "ascending": False},
                "limit": limit,
            }
        )
        return {
            "jobs": [
                {
                    "job_id": r.get("id"),
                    "project_id": r.get("project_id"),
                    "type": r.get("type"),
                    "status": r.get("status"),
                    "created_at": r.get("created_at"),
                    "error_message": r.get("error_message"),
                }
                for r in rows
            ]
        }

    def _tool_compare_experiments(self, args: dict[str, Any]) -> dict[str, Any]:
        job_ids = args.get("job_ids")
        project_id = args.get("project_id")
        limit = max(1, min(int(args.get("limit", 20)), 100))

        if isinstance(job_ids, list) and job_ids:
            jobs = [self._fetch_job(str(jid)) for jid in job_ids]
        else:
            filters = [{"op": "eq", "col": "project_id", "val": str(project_id)}] if project_id else []
            jobs = self.portal.query(
                {
                    "table": "jobs",
                    "op": "select",
                    "filters": filters,
                    "orderBy": {"col": "created_at", "ascending": False},
                    "limit": limit,
                }
            )

        mapping_rows = []
        synthesis_rows = []
        for job in jobs:
            jtype = job.get("type")
            info = job.get("info") or {}
            if jtype == "mapping":
                benches = info.get("benchmarks") or {}
                if isinstance(benches, dict):
                    for bname, bres in benches.items():
                        if not isinstance(bres, dict):
                            continue
                        mapping_rows.append(
                            {
                                "job_id": job.get("id"),
                                "project_id": job.get("project_id"),
                                "benchmark": bname,
                                "status": bres.get("status"),
                                "compiled_ii": bres.get("compiled_ii"),
                                "rec_mii": bres.get("rec_mii"),
                                "res_mii": bres.get("res_mii"),
                                "execution_time_ms": bres.get("execution_time_ms"),
                            }
                        )
            elif jtype == "synthesis":
                synthesis_rows.append(
                    {
                        "job_id": job.get("id"),
                        "project_id": job.get("project_id"),
                        "status": job.get("status"),
                        "platform": info.get("platform"),
                        "tileArea": info.get("tileArea"),
                        "tilePower": info.get("tilePower"),
                        "spmArea": info.get("spmArea"),
                        "spmPower": info.get("spmPower"),
                        "timeCost": info.get("timeCost"),
                    }
                )

        return {
            "mapping_experiments": mapping_rows,
            "synthesis_experiments": synthesis_rows,
        }

    def _tool_read_artifact(self, args: dict[str, Any]) -> dict[str, Any]:
        bucket = str(args.get("bucket") or "job-artifacts")
        rel_path = str(args.get("path") or "").strip()
        max_chars = max(256, min(int(args.get("max_chars", 8000)), 64000))
        if not rel_path:
            raise ValueError("'path' is required.")

        # Also accept a full `/api/storage/<bucket>/<rel_path>` URL directly.
        parsed = _strip_storage_prefix(rel_path)
        if parsed is not None:
            bucket, rel_path = parsed

        target = self.portal.resolve_storage_file(bucket, rel_path)
        if target is None or not target.is_file():
            raise FileNotFoundError(f"Artifact not found: {bucket}/{rel_path}")

        text = target.read_text(encoding="utf-8", errors="replace")
        truncated = len(text) > max_chars
        return {
            "bucket": bucket,
            "path": rel_path,
            "size_bytes": target.stat().st_size,
            "truncated": truncated,
            "content": text[:max_chars],
        }

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def _fetch_job(self, job_id: str) -> dict[str, Any]:
        return self.portal.query(
            {
                "table": "jobs",
                "op": "select",
                "filters": [{"op": "eq", "col": "id", "val": job_id}],
                "single": True,
            }
        )

    def _format_mapping_response(self, job: dict[str, Any]) -> dict[str, Any]:
        info = job.get("info") or {}
        raw_benches = info.get("benchmarks") or {}
        formatted: dict[str, Any] = {}
        if isinstance(raw_benches, dict):
            for bname, bres in raw_benches.items():
                if not isinstance(bres, dict):
                    continue
                diag = _classify_mapping_bottleneck(bres)
                formatted[bname] = {
                    "status": bres.get("status"),
                    "compiled_ii": bres.get("compiled_ii"),
                    "rec_mii": bres.get("rec_mii"),
                    "res_mii": bres.get("res_mii"),
                    "execution_time_ms": bres.get("execution_time_ms"),
                    "bottleneck_classification": diag["classification"],
                    "hint": diag["hint"],
                    "error": bres.get("error"),
                    "graph_files": bres.get("graph_files") or [],
                    "instruction_file": bres.get("instruction_file"),
                }
        return {
            "job_id": job.get("id"),
            "project_id": job.get("project_id"),
            "status": job.get("status"),
            "error_message": job.get("error_message"),
            "summary": info.get("summary") or {},
            "benchmarks": formatted,
        }

    # ------------------------------------------------------------------
    # Tool JSON Schemas
    # ------------------------------------------------------------------
    @staticmethod
    def _build_tool_specs() -> list[dict[str, Any]]:
        return [
            {
                "name": "list_projects",
                "description": "List all CGRA-Flow projects in the local workspace with topology summaries.",
                "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
            },
            {
                "name": "get_project",
                "description": "Read a project's full CGRA architecture JSON, supported FU types, and built-in benchmarks.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "project_id": {"type": "string", "default": "local-default"},
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "update_architecture",
                "description": (
                    "Validate a Portal CGRA architecture JSON against both Neura and VectorCGRA schemas, "
                    "and optionally save it to the shared project (immediately visible in the Web UI)."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "project_id": {"type": "string", "default": "local-default"},
                        "architecture": {
                            "type": "object",
                            "description": "Portal architecture JSON (either raw architecture dict or wrapped as {'architecture': {...}}).",
                        },
                        "name": {"type": "string", "description": "Optional project display name."},
                        "validate_only": {
                            "type": "boolean",
                            "default": False,
                            "description": "If true, validate and preview Neura/VectorCGRA YAML without saving.",
                        },
                    },
                    "required": ["architecture"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "run_mapping",
                "description": (
                    "Compile and map built-in benchmarks or a custom C/C++/MLIR kernel onto the project's CGRA "
                    "using Neura (mlir-neura-opt). Returns compiled_ii, rec_mii, res_mii, and bottleneck classification."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "project_id": {"type": "string", "default": "local-default"},
                        "benchmarks": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": f"Built-in benchmarks ({', '.join(sorted(BENCHMARK_SOURCES.keys()))}) or custom kernel name.",
                        },
                        "custom_kernel": {
                            "type": "object",
                            "description": "Optional custom C/C++/MLIR kernel source to compile and map.",
                            "properties": {
                                "name": {"type": "string"},
                                "ext": {"type": "string", "enum": [".c", ".cpp", ".cc", ".cxx", ".mlir"]},
                                "content": {"type": "string"},
                            },
                            "required": ["name", "ext", "content"],
                        },
                        "wait": {"type": "boolean", "default": True},
                        "timeout_seconds": {"type": "integer", "default": 120},
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "inspect_mapping_diagnostics",
                "description": (
                    "Inspect structured bottlenecks for a completed mapping job: bottleneck classification "
                    "(recurrence/resource/routing), DFG opcode histogram, and per-tile instruction counts."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "job_id": {"type": "string"},
                        "benchmark": {"type": "string", "description": "Optional benchmark name; defaults to first benchmark."},
                    },
                    "required": ["job_id"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "submit_hardware_job",
                "description": (
                    "Submit an asynchronous hardware flow job: 'verilog-generation' (PyMTL3 -> SystemVerilog), "
                    "'run_tests' (VectorCGRA pytest), 'synthesis' (CACTI + Yosys + OpenSTA PPA), or "
                    "'layout' (OpenROAD RTL-to-Layout; hours-long, use only for final Pareto candidate)."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "project_id": {"type": "string", "default": "local-default"},
                        "stage": {
                            "type": "string",
                            "enum": ["verilog-generation", "run_tests", "synthesis", "layout"],
                        },
                        "options": {
                            "type": "object",
                            "description": "Stage-specific options (e.g., platform, sramTechNm for synthesis).",
                        },
                    },
                    "required": ["stage"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "get_job_status",
                "description": "Check the status, progress, and PPA/mapping outputs of a job, or list recent jobs.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "job_id": {"type": "string", "description": "Specific job ID to inspect."},
                        "project_id": {"type": "string", "description": "Optional filter when listing recent jobs."},
                        "limit": {"type": "integer", "default": 10},
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "compare_experiments",
                "description": "Aggregate mapping (II, rec_mii, res_mii) and synthesis (area, power) metrics across jobs for Pareto comparison.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "job_ids": {"type": "array", "items": {"type": "string"}},
                        "project_id": {"type": "string"},
                        "limit": {"type": "integer", "default": 20},
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "read_artifact",
                "description": "Read a stored text artifact (e.g., generated SystemVerilog, DFG JSON, or instructions JSON) with truncation.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "bucket": {"type": "string", "default": "job-artifacts"},
                        "path": {"type": "string", "description": "Relative path inside bucket or `/api/storage/...` URL."},
                        "max_chars": {"type": "integer", "default": 8000},
                    },
                    "required": ["path"],
                    "additionalProperties": False,
                },
            },
        ]


# ----------------------------------------------------------------------
# Stdio transport & HTTP bridge CLI
# ----------------------------------------------------------------------
def serve_stdio(server: CGRAFlowMCPServer) -> None:
    """Runs newline-delimited JSON-RPC 2.0 MCP over stdin/stdout."""
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as exc:
            resp = CGRAFlowMCPServer._jsonrpc_error(None, -32700, f"Parse error: {exc}")
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()
            continue

        resp = server.handle_message(msg)
        if resp is not None:
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()


def bridge_stdio_to_http(mcp_url: str) -> None:
    """Forwards stdio JSON-RPC lines to a running CGRA-Flow HTTP `/mcp` endpoint."""
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        req = urllib.request.Request(
            mcp_url,
            data=line.encode("utf-8"),
            method="POST",
            headers={"Content-Type": "application/json", "Accept": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=1800) as resp:
                body = resp.read().decode("utf-8").strip()
                if body:
                    sys.stdout.write(body + "\n")
                    sys.stdout.flush()
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace").strip()
            if err_body:
                sys.stdout.write(err_body + "\n")
            else:
                sys.stdout.write(
                    json.dumps(CGRAFlowMCPServer._jsonrpc_error(None, -32603, f"HTTP {exc.code}: {exc.reason}")) + "\n"
                )
            sys.stdout.flush()
        except Exception as exc:
            sys.stdout.write(
                json.dumps(CGRAFlowMCPServer._jsonrpc_error(None, -32603, f"Bridge error: {exc}")) + "\n"
            )
            sys.stdout.flush()


def main(argv: Optional[list[str]] = None) -> None:
    parser = argparse.ArgumentParser(description="CGRA-Flow MCP Server (stdio or HTTP bridge)")
    parser.add_argument(
        "--stdio",
        action="store_true",
        help="Run MCP server directly over stdin/stdout using local PortalBackend (default when --url is not set).",
    )
    parser.add_argument(
        "--url",
        default=None,
        help="Bridge stdin/stdout MCP traffic to a running CGRA-Flow HTTP server (e.g., http://127.0.0.1:8080/mcp).",
    )
    parser.add_argument(
        "--repo-root",
        default=str(REPO_ROOT),
        help="CGRA-Flow repository root path (default: auto-detected).",
    )
    args = parser.parse_args(argv)

    if args.url:
        bridge_stdio_to_http(args.url)
        return

    portal = PortalBackend(Path(args.repo_root))
    serve_stdio(CGRAFlowMCPServer(portal))


if __name__ == "__main__":
    main()
