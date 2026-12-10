"""Unit and HTTP API tests for CGRA-Flow local offline Web UI (`web_ui`)."""

from __future__ import annotations

import json
import sys
import threading
import urllib.request
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from web_ui.server import create_server
from web_ui.state import WorkspaceState


def _http_json(url: str, method: str = "GET", body: dict | None = None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    with urllib.request.urlopen(req, timeout=10) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


def test_workspace_state_live_mutations_and_yaml():
    ws = WorkspaceState(REPO_ROOT)
    snap = ws.to_dict()
    assert snap["multi_cgra"]["rows"] == 2
    assert snap["multi_cgra"]["cols"] == 2
    assert snap["cgra"]["rows"] == 4
    assert snap["cgra"]["columns"] == 4
    assert len(snap["cgra"]["tiles"]) == 16

    # Live non-square Multi-CGRA resize & selection
    snap = ws.update_multi_cgra({"rows": 2, "cols": 3, "selected_row": 1, "selected_col": 2})
    assert snap["multi_cgra"]["selected_id"] == 5

    # Live single-CGRA resize + memory update
    snap = ws.update_cgra({"rows": 3, "columns": 4, "config_mem_size": 32, "data_mem_size": 8})
    assert snap["cgra"]["rows"] == 3
    assert snap["cgra"]["columns"] == 4
    assert snap["cgra"]["config_mem_size"] == 32
    assert snap["cgra"]["data_mem_size"] == 8

    # Live tile disable + FU toggle
    snap = ws.update_tile({"tile_id": 5, "disabled": True, "fu_dict": {"mul": False}})
    t5 = next(t for t in snap["cgra"]["tiles"] if t["id"] == 5)
    assert t5["disabled"] is True
    assert t5["fu_dict"]["mul"] == 0

    # Live SPM port toggle
    snap = ws.update_spm({"port": 0, "disabled": True})
    assert snap["cgra"]["spm"]["ports"][0]["disabled"] is True
    assert snap["cgra"]["spm"]["read_ports"] == 2

    # Both YAML formats generate cleanly and include overrides
    vec_yaml = ws.build_vector_arch_yaml()
    neura_yaml = ws.build_neura_arch_yaml()
    assert "multi_cgra_defaults:" in vec_yaml
    assert "tile_overrides:" in vec_yaml
    assert "per_cgra_defaults:" in neura_yaml
    assert "ctrl_mem_items: 32" in neura_yaml

    # Reset restores all tiles
    snap = ws.reset_cgra()
    assert all(not t["disabled"] for t in snap["cgra"]["tiles"])


def test_workspace_apply_ai_config():
    ws = WorkspaceState(REPO_ROOT)
    snap = ws.apply_ai_config(
        {
            "multi_cgra_rows": 1,
            "multi_cgra_columns": 2,
            "cgra_rows": 3,
            "cgra_columns": 3,
            "configMemSize": 64,
            "data_spm_kb": 16,
            "fu_types": ["add", "mul", "mem", "phi"],
        }
    )
    assert snap["multi_cgra"]["rows"] == 1
    assert snap["multi_cgra"]["cols"] == 2
    assert snap["cgra"]["rows"] == 3
    assert snap["cgra"]["columns"] == 3
    assert snap["cgra"]["config_mem_size"] == 64
    assert snap["cgra"]["data_mem_size"] == 16
    t0 = snap["cgra"]["tiles"][0]
    assert t0["fu_dict"]["add"] == 1
    assert t0["fu_dict"]["fdiv"] == 0


def test_http_server_endpoints_and_static():
    server = create_server(host="127.0.0.1", port=0, repo_root=REPO_ROOT)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"
    try:
        st, health = _http_json(f"{base}/api/health")
        assert st == 200 and health["ok"] is True

        st, state = _http_json(f"{base}/api/state")
        assert st == 200 and state["cgra"]["rows"] == 4

        st, updated = _http_json(f"{base}/api/tile", "POST", {"tile_id": 0, "disabled": True})
        assert st == 200
        assert next(t for t in updated["cgra"]["tiles"] if t["id"] == 0)["disabled"] is True

        st, yml = _http_json(f"{base}/api/arch-yaml?format=neura")
        assert st == 200 and "existence: false" in yml["yaml"]

        st, files = _http_json(f"{base}/api/files")
        assert st == 200 and isinstance(files["benchmarks"], list)

        st, ai_cfg = _http_json(f"{base}/api/ai/config")
        assert st == 200 and "OpenAI" in ai_cfg["providers"]
    finally:
        server.shutdown()
        server.server_close()
