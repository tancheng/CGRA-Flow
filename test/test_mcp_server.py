"""Unit and HTTP/stdio integration tests for CGRA-Flow MCP server (`web_ui.mcp_server`)."""

from __future__ import annotations

import io
import json
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from web_ui.mcp_server import (
    CGRAFlowMCPServer,
    _classify_mapping_bottleneck,
    _summarize_dfg_json,
    _summarize_instructions_json,
    serve_stdio,
)
from web_ui.portal_backend import PortalBackend
from web_ui.server import create_server


SAMPLE_ARCH = {
    "architecture": {
        "name": "CoDesignCGRA",
        "multiCgraRows": 1,
        "multiCgraColumns": 1,
        "interTopology": "Mesh",
        "totalSramKb": 256,
        "dataBitwidth": 16,
        "vectorLanes": 1,
        "CGRAs": [
            {
                "x": 0,
                "y": 0,
                "perCgraRows": 2,
                "perCgraColumns": 2,
                "configMemoryEntries": 16,
                "sramBanks": 4,
                "intraTopology": "Mesh",
                "PEs": [
                    {"id": "pe-0-0-0-0", "x": 0, "y": 0, "disabled": False, "tileFunctionalUnits": {"add": True, "mul": True}},
                    {"id": "pe-0-0-0-1", "x": 1, "y": 0, "disabled": False, "tileFunctionalUnits": {"add": True, "mem": True}},
                ],
            }
        ],
        "PEConnections": [],
    }
}


def _mcp_post(url: str, payload: dict) -> tuple[int, dict | None]:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        method="POST",
        headers={"Content-Type": "application/json", "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        raw = resp.read().decode("utf-8").strip()
        return resp.status, (json.loads(raw) if raw else None)


def test_bottleneck_classification_and_summaries():
    assert _classify_mapping_bottleneck({"status": "success", "compiled_ii": 1, "rec_mii": 1, "res_mii": 1})["classification"] == "optimal_ii_1"
    assert _classify_mapping_bottleneck({"status": "success", "compiled_ii": 4, "rec_mii": 4, "res_mii": 2})["classification"] == "recurrence_bound"
    assert _classify_mapping_bottleneck({"status": "success", "compiled_ii": 3, "rec_mii": 1, "res_mii": 3})["classification"] == "resource_bound"
    assert _classify_mapping_bottleneck({"status": "success", "compiled_ii": 5, "rec_mii": 2, "res_mii": 2})["classification"] == "routing_or_register_bound"
    assert _classify_mapping_bottleneck({"status": "failed", "error": "no route"})["classification"] == "mapping_failed"

    dfg_summary = _summarize_dfg_json(
        {
            "objects": [{"label": "neura.mul(a, b)"}, {"label": "neura.add(c, d)"}, {"label": "neura.add(e, f)"}],
            "edges": [{"tail": 0, "head": 1}, {"tail": 1, "head": 2}],
        }
    )
    assert dfg_summary["node_count"] == 3
    assert dfg_summary["edge_count"] == 2
    assert dfg_summary["top_opcodes"]["neura.add"] == 2

    inst_summary = _summarize_instructions_json(
        {
            "array_config": {
                "columns": 2,
                "rows": 2,
                "cores": [
                    {
                        "column": 0,
                        "row": 0,
                        "core_id": "0",
                        "entries": [{"instructions": [{"operations": [{"opcode": "MUL"}, {"opcode": "ADD"}]}]}],
                    },
                    {
                        "column": 1,
                        "row": 0,
                        "core_id": "1",
                        "entries": [{"instructions": [{"operations": [{"opcode": "ADD"}]}]}],
                    },
                ],
            }
        }
    )
    assert inst_summary["active_tile_count"] == 2
    assert inst_summary["instructions_per_tile"]["(0,0)"] == 2
    assert inst_summary["instructions_per_tile"]["(1,0)"] == 1
    assert inst_summary["opcode_histogram"]["ADD"] == 2


def test_mcp_http_shares_live_state_with_web_ui(tmp_path: Path):
    fake_repo = tmp_path / "repo"
    (fake_repo / "build" / "web_ui").mkdir(parents=True)

    server = create_server(host="127.0.0.1", port=0, repo_root=fake_repo)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        mcp_url = f"http://127.0.0.1:{port}/mcp"

        # 1. Health endpoint advertises /mcp
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=5) as resp:
            health = json.loads(resp.read().decode("utf-8"))
            assert health["ok"] is True
            assert health["mcp"] == "/mcp"

        # 2. Initialize + notification + tools/list + resources/read
        status, init_resp = _mcp_post(mcp_url, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        assert status == 200 and init_resp is not None
        assert init_resp["result"]["serverInfo"]["name"] == "cgra-flow"

        status, notif_resp = _mcp_post(mcp_url, {"jsonrpc": "2.0", "method": "notifications/initialized"})
        assert status == 202 and notif_resp is None

        status, tools_resp = _mcp_post(mcp_url, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        assert status == 200 and tools_resp is not None
        tool_names = {t["name"] for t in tools_resp["result"]["tools"]}
        assert {"list_projects", "get_project", "update_architecture", "run_mapping", "inspect_mapping_diagnostics", "submit_hardware_job", "get_job_status", "compare_experiments", "read_artifact"}.issubset(tool_names)

        status, res_resp = _mcp_post(
            mcp_url,
            {"jsonrpc": "2.0", "id": 3, "method": "resources/read", "params": {"uri": "cgra-flow://capabilities"}},
        )
        assert status == 200 and res_resp is not None
        caps = json.loads(res_resp["result"]["contents"][0]["text"])
        assert "fir" in caps["builtin_benchmarks"]
        assert "add" in caps["fu_types"]

        # 3. Validate-only does not mutate project; saving updates shared PortalBackend seen by Web UI
        status, val_resp = _mcp_post(
            mcp_url,
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "update_architecture",
                    "arguments": {"project_id": "local-default", "architecture": SAMPLE_ARCH, "validate_only": True},
                },
            },
        )
        assert status == 200 and val_resp is not None
        val_data = val_resp["result"]["structuredContent"]
        assert val_data["valid"] is True and val_data["saved"] is False

        status, save_resp = _mcp_post(
            mcp_url,
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {
                    "name": "update_architecture",
                    "arguments": {"project_id": "local-default", "architecture": SAMPLE_ARCH, "name": "Live Co-Design"},
                },
            },
        )
        assert status == 200 and save_resp is not None
        assert save_resp["result"]["structuredContent"]["saved"] is True

        # Verify Web UI `/api/db/query` sees the exact same updated architecture immediately!
        status, db_resp = _mcp_post(
            f"http://127.0.0.1:{port}/api/db/query",
            {
                "table": "projects",
                "op": "select",
                "filters": [{"op": "eq", "col": "id", "val": "local-default"}],
                "single": True,
            },
        )
        assert status == 200 and db_resp is not None
        assert db_resp["data"]["name"] == "Live Co-Design"
        assert db_resp["data"]["data"]["architecture"]["dataBitwidth"] == 16
        # Verify PEConnections were auto-populated for the Web UI canvas
        conns = db_resp["data"]["data"]["architecture"]["PEConnections"]
        assert len(conns) == 1
        assert conns[0]["bidirectional"] is True
        assert conns[0]["source"]["peId"] == "pe-0-0-0-0" and conns[0]["destination"]["peId"] == "pe-0-0-0-1"

        # 4. GET /mcp returns 405 Method Not Allowed per stateless Streamable HTTP
        try:
            urllib.request.urlopen(mcp_url, timeout=5)
            raise AssertionError("Expected HTTP 405 on GET /mcp")
        except urllib.error.HTTPError as exc:
            assert exc.code == 405
    finally:
        server.shutdown()
        server.server_close()


def test_mcp_diagnostics_compare_and_stdio_transport(tmp_path: Path):
    fake_repo = tmp_path / "repo"
    (fake_repo / "build" / "web_ui").mkdir(parents=True)
    portal = PortalBackend(fake_repo)
    mcp = CGRAFlowMCPServer(portal)

    # Seed a completed mapping job + artifacts and a synthesis job to test diagnostics, read_artifact, and compare_experiments.
    dfg_url = portal._store_artifact(
        "job-artifacts",
        "map-1/fir/tmp-generated-dfg.json",
        json.dumps({"objects": [{"label": "neura.mul"}, {"label": "neura.add"}], "edges": [{"tail": 0, "head": 1}]}).encode("utf-8"),
    )
    inst_url = portal._store_artifact(
        "job-artifacts",
        "map-1/fir/tmp-generated-instructions.json",
        json.dumps({"tiles": [{"tile_x": 0, "tile_y": 0, "entries": [{"opcode": "mul"}, {"opcode": "add"}]}]}).encode("utf-8"),
    )
    with portal._lock:
        portal._db["jobs"].append(
            {
                "id": "map-1",
                "project_id": "local-default",
                "type": "mapping",
                "status": "success",
                "created_at": "2026-12-14T00:00:00Z",
                "info": {
                    "benchmarks": {
                        "fir": {
                            "status": "success",
                            "compiled_ii": 3,
                            "rec_mii": 3,
                            "res_mii": 1,
                            "execution_time_ms": 420,
                            "graph_files": [{"file": "tmp-generated-dfg.json", "publicUrl": dfg_url}],
                            "instruction_file": {"file": "tmp-generated-instructions.json", "publicUrl": inst_url},
                        }
                    }
                },
            }
        )
        portal._db["jobs"].append(
            {
                "id": "syn-1",
                "project_id": "local-default",
                "type": "synthesis",
                "status": "success",
                "created_at": "2026-12-14T00:01:00Z",
                "info": {
                    "platform": "asap7",
                    "tileArea": 0.1234,
                    "tilePower": 4.5,
                    "spmArea": 0.05,
                    "spmPower": 1.2,
                    "timeCost": 32.0,
                },
            }
        )
        portal._save_db_unlocked()

    diag = mcp.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 10,
            "method": "tools/call",
            "params": {"name": "inspect_mapping_diagnostics", "arguments": {"job_id": "map-1"}},
        }
    )
    assert diag is not None
    diag_data = diag["result"]["structuredContent"]
    assert diag_data["diagnosis"]["classification"] == "recurrence_bound"
    assert diag_data["dfg_summary"]["node_count"] == 2
    assert diag_data["instruction_summary"]["active_tile_count"] == 1

    cmp_resp = mcp.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 11,
            "method": "tools/call",
            "params": {"name": "compare_experiments", "arguments": {"project_id": "local-default"}},
        }
    )
    assert cmp_resp is not None
    cmp_data = cmp_resp["result"]["structuredContent"]
    assert len(cmp_data["mapping_experiments"]) == 1
    assert cmp_data["synthesis_experiments"][0]["tileArea"] == 0.1234

    art_resp = mcp.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 12,
            "method": "tools/call",
            "params": {"name": "read_artifact", "arguments": {"path": dfg_url}},
        }
    )
    assert art_resp is not None
    assert "neura.mul" in art_resp["result"]["structuredContent"]["content"]

    # Test stdio transport loop directly
    stdin_buf = io.StringIO(
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}) + "\n"
        + json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n"
    )
    stdout_buf = io.StringIO()
    with patch.object(sys, "stdin", stdin_buf), patch.object(sys, "stdout", stdout_buf):
        serve_stdio(mcp)
    lines = [json.loads(line) for line in stdout_buf.getvalue().splitlines() if line.strip()]
    assert lines == [{"jsonrpc": "2.0", "id": 1, "result": {}}]
