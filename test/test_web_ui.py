"""Unit and HTTP API tests for CGRA-Flow local offline Portal Web UI (`web_ui`)."""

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

from common.portal_arch import portal_arch_to_neura_yaml, portal_arch_to_vector_cgra_yaml
from web_ui.portal_backend import BENCHMARK_SOURCES, PortalBackend
from web_ui.server import create_server


def _http_json(url: str, method: str = "GET", body: dict | None = None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    with urllib.request.urlopen(req, timeout=10) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


def test_portal_arch_converters_handle_disabled_tiles_and_config_mem():
    sample_arch = {
        "architecture": {
            "name": "TestCGRA",
            "multiCgraRows": 1,
            "multiCgraColumns": 2,
            "interTopology": "Mesh",
            "totalSramKb": 512,
            "dataBitwidth": 32,
            "vectorLanes": 2,
            "CGRAs": [
                {
                    "x": 0,
                    "y": 0,
                    "perCgraRows": 4,
                    "perCgraColumns": 4,
                    "configMemoryEntries": 24,
                    "sramBanks": 8,
                    "intraTopology": "Mesh",
                    "PEs": [
                        {"id": "pe-0-0-2-1", "x": 1, "y": 2, "disabled": True, "tileFunctionalUnits": {"alu": True}},
                        {"id": "pe-0-0-0-0", "x": 0, "y": 0, "disabled": False, "tileFunctionalUnits": {"alu": True, "mul": True}},
                        {"id": "pe-0-0-0-1", "x": 1, "y": 0, "disabled": False, "tileFunctionalUnits": {"alu": True}},
                    ],
                },
                {
                    "x": 1,
                    "y": 0,
                    "perCgraRows": 3,
                    "perCgraColumns": 3,
                    "configMemoryEntries": 24,
                    "sramBanks": 8,
                    "intraTopology": "Mesh",
                    "PEs": [],
                },
            ],
            "PEConnections": [
                {"from": {"peId": "pe-0-0-0-0"}, "to": {"peId": "pe-0-0-0-1"}, "disabled": True}
            ],
        }
    }

    neura = portal_arch_to_neura_yaml(sample_arch)
    assert neura["per_cgra_defaults"]["ctrl_mem_items"] == 24
    assert any(ov["tile_x"] == 1 and ov["tile_y"] == 2 and ov["existence"] is False for ov in neura["tile_overrides"])
    assert any(ov["tile_x"] == 0 and ov["tile_y"] == 0 and ov["fu_types"] == ["add", "mul"] for ov in neura["tile_overrides"])
    assert len(neura["link_overrides"]) == 1
    assert neura["link_overrides"][0]["src_tile_x"] == 0 and neura["link_overrides"][0]["dst_tile_x"] == 1

    vcgra = portal_arch_to_vector_cgra_yaml(sample_arch)
    assert vcgra["multi_cgra_defaults"]["columns"] == 2
    assert vcgra["cgra_defaults"]["configMemSize"] == 24
    assert vcgra["cgra_overrides"] == [{"cgra_x": 1, "cgra_y": 0, "rows": 3, "columns": 3}]
    assert any(ov["tile_x"] == 1 and ov["tile_y"] == 2 and ov["existence"] is False for ov in vcgra["tile_overrides"])
    assert any(ov["tile_x"] == 0 and ov["tile_y"] == 0 and ov["fu_types"] == ["add", "mul"] for ov in vcgra["tile_overrides"])
    assert len(vcgra["link_overrides"]) == 1


def test_portal_backend_recovers_stale_jobs_array_insert_and_storage(tmp_path: Path):
    fake_repo = tmp_path / "repo"
    (fake_repo / "build" / "web_ui").mkdir(parents=True)
    db_path = fake_repo / "build" / "web_ui" / "db.json"
    db_path.write_text(
        json.dumps(
            {
                "projects": [],
                "jobs": [
                    {"id": "stale-1", "project_id": "local-default", "type": "mapping", "status": "running", "info": {}}
                ],
            }
        ),
        encoding="utf-8",
    )

    backend = PortalBackend(fake_repo)
    proj = backend.query({"table": "projects", "op": "select", "filters": [{"op": "eq", "col": "id", "val": "local-default"}], "single": True})
    assert proj["id"] == "local-default"

    # Array insert used by DashboardPage
    created = backend.query(
        {"table": "projects", "op": "insert", "payload": [{"name": "P2", "data": {"architecture": {"multiCgraRows": 1}}}], "single": True}
    )
    assert created["name"] == "P2" and created["data"]["architecture"]["multiCgraRows"] == 1

    # Malformed batch insert must reject without leaving partial rows behind
    before_count = len(backend.query({"table": "projects", "op": "select"}))
    try:
        backend.query({"table": "projects", "op": "insert", "payload": [{"name": "Partial"}, 42]})
        raise AssertionError("Expected ValueError for non-dict batch item")
    except ValueError:
        pass
    assert len(backend.query({"table": "projects", "op": "select"})) == before_count

    stale = backend.query({"table": "jobs", "op": "select", "filters": [{"op": "eq", "col": "id", "val": "stale-1"}], "single": True})
    assert stale["status"] == "failed"
    assert "restart" in (stale.get("error_message") or "").lower()

    url = backend._store_artifact("job-artifacts", "j1/fir/out.json", b'{"ok":true}')
    assert url == "/api/storage/job-artifacts/j1/fir/out.json"
    resolved = backend.resolve_storage_file("job-artifacts", "j1/fir/out.json")
    assert resolved is not None and resolved.read_bytes() == b'{"ok":true}'


def test_insert_refuses_an_id_that_already_exists(tmp_path: Path):
    # A job's files live under its id, so a second run must not reuse it.
    backend = PortalBackend(tmp_path)
    for payload in ({"id": "local-default", "name": "again"},
                    [{"id": "p2", "name": "a"}, {"id": "p2", "name": "b"}]):
        try:
            backend.query({"table": "projects", "op": "insert", "payload": payload})
            raise AssertionError("Expected ValueError for a reused id")
        except ValueError as e:
            assert "already exists" in str(e)
    ids = [p["id"] for p in backend.query({"table": "projects", "op": "select"})]
    assert ids.count("local-default") == 1 and "p2" not in ids


def test_rtl_verify_uses_the_width_the_mapping_was_exported_with(tmp_path: Path):
    from web_ui.portal_backend import _mapped_data_bitwidth

    arch = tmp_path / "architecture.yaml"
    arch.write_text("link_defaults:\n  latency: 1\n  bandwidth: 32\n", encoding="utf-8")
    assert _mapped_data_bitwidth(arch, 16) == 32
    # Jobs without the file or the field use the project's setting.
    assert _mapped_data_bitwidth(tmp_path / "missing.yaml", 16) == 16
    arch.write_text("per_cgra_defaults: {rows: 4}\n", encoding="utf-8")
    assert _mapped_data_bitwidth(arch, 16) == 16


def test_port_check_refuses_a_cgra_too_large_to_walk():
    from common.portal_arch import _cgra_dims, _check_tile_ports

    try:
        _check_tile_ports(10**9, 10**9, "mesh", [])
        raise AssertionError("Expected ValueError for a huge CGRA")
    except ValueError as e:
        assert "at most 4096 tiles" in str(e)
    try:
        _cgra_dims({}, 4, 4, 10**6, 10**6)
        raise AssertionError("Expected ValueError for a huge grid")
    except ValueError as e:
        assert "at most 4096 CGRAs" in str(e)


def test_http_server_portal_db_and_csrf_guards(tmp_path: Path):
    import urllib.error

    server = create_server(host="127.0.0.1", port=0, repo_root=tmp_path)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"
    try:
        st, health = _http_json(f"{base}/api/health")
        assert st == 200 and health["ok"] is True

        st, res = _http_json(
            f"{base}/api/db/query",
            "POST",
            {"table": "projects", "op": "select", "filters": [{"op": "eq", "col": "id", "val": "local-default"}], "single": True},
        )
        assert st == 200 and res["data"]["id"] == "local-default"

        # Non-JSON Content-Type POST is rejected with 403
        bad_ct = urllib.request.Request(
            f"{base}/api/db/query",
            data=b'{"table":"projects","op":"delete"}',
            method="POST",
            headers={"Content-Type": "text/plain"},
        )
        try:
            urllib.request.urlopen(bad_ct, timeout=5)
            raise AssertionError("Expected 403 for text/plain POST")
        except urllib.error.HTTPError as err:
            assert err.code == 403

        # Cross-origin, scheme-mismatched, and malformed Origin POSTs are rejected with 403
        for bad_orig in ("https://evil.example", f"https://127.0.0.1:{port}", "http://["):
            bad_origin = urllib.request.Request(
                f"{base}/api/db/query",
                data=b'{"table":"projects","op":"delete"}',
                method="POST",
                headers={"Content-Type": "application/json", "Origin": bad_orig},
            )
            try:
                urllib.request.urlopen(bad_origin, timeout=5)
                raise AssertionError(f"Expected 403 for Origin={bad_orig}")
            except urllib.error.HTTPError as err:
                assert err.code == 403

        # DNS rebinding: matching non-loopback Origin and Host are rejected with 403
        rebind = urllib.request.Request(
            f"{base}/api/db/query",
            data=b'{"table":"projects","op":"delete"}',
            method="POST",
            headers={"Content-Type": "application/json", "Origin": f"http://attacker.example:{port}", "Host": f"attacker.example:{port}"},
        )
        try:
            urllib.request.urlopen(rebind, timeout=5)
            raise AssertionError("Expected 403 for rebound Host")
        except urllib.error.HTTPError as err:
            assert err.code == 403

        assert set(["bicg", "fir", "histogram", "relu", "axpy", "fft", "gemm", "gemv", "spmv"]).issubset(BENCHMARK_SOURCES.keys())
    finally:
        server.shutdown()
        server.server_close()


def test_tool_runners_cacti_yosys_and_openroad(tmp_path: Path):
    import os
    from common.tool_runners import (
        parse_cacti_output,
        parse_opensta_power,
        parse_yosys_area,
        prepare_openroad_files,
    )

    opensta_sample = (
        "Group                  Internal  Switching    Leakage      Total\n"
        "                          Power      Power      Power      Power (Watts)\n"
        "----------------------------------------------------------------\n"
        "Total                  2.36e-02   9.37e-03   5.17e-03   3.82e-02 100.0%\n"
    )
    pwr_mw = parse_opensta_power(opensta_sample)
    assert pwr_mw is not None and abs(pwr_mw - 38.2) < 1e-6
    assert parse_opensta_power("no power line here") is None

    cacti_sample = (
        "Power Components:\n"
        "  Data array: Total dynamic read energy/access  (nJ): 0.05\n"
        "  Data side (with Output driver) (ns): 2.0\n"
        "  Data array: Area (mm2): 0.123\n"
    )
    res = parse_cacti_output(cacti_sample)
    assert res is not None and abs(res.spm_power_mw - 25.0) < 1e-6 and abs(res.spm_area_mm2 - 0.123) < 1e-6
    assert parse_cacti_output("invalid output") is None

    yosys_sample = "   Chip area for top module '\\CgraTemplateRTL': 125000.0\n"
    area = parse_yosys_area(yosys_sample)
    assert area is not None and abs(area - 0.125) < 1e-9

    cwd_before = os.getcwd()
    v_dir = tmp_path / "build" / "verilog"
    v_dir.mkdir(parents=True)
    (v_dir / "design.v").write_text(
        "module CgraTemplateRTL__abc123 (\n  input logic clk\n);\nendmodule\n",
        encoding="utf-8",
    )
    sdc = tmp_path / "constraint.sdc"
    sdc.write_text("create_clock -period 10 [get_ports clk]\n", encoding="utf-8")
    cfg = tmp_path / "config.mk"
    cfg.write_text("export PLATFORM = sky130hd\nexport DESIGN_NAME = CgraTemplateRTL\n", encoding="utf-8")
    orfs_dir = tmp_path / "orfs_flow"

    dst_cfg = prepare_openroad_files(
        tmp_path,
        platform_name="asap7",
        constraint_file=sdc,
        config_file=cfg,
        verilog_dir=v_dir,
        orfs_flow_dir=orfs_dir,
        run_sv2v=False,
    )
    assert os.getcwd() == cwd_before
    copied_v = (orfs_dir / "designs" / "src" / "CgraTemplateRTL" / "CgraTemplateRTL.v").read_text(encoding="utf-8")
    assert copied_v.startswith("module CgraTemplateRTL (\n  input logic clk\n")
    assert dst_cfg.read_text(encoding="utf-8").splitlines()[0] == "export PLATFORM         = asap7"

    # PyMTL3 SystemVerilog places `(` on the line after `module CgraTemplateRTL__...`;
    # renaming must not inject a duplicate `(`.
    (v_dir / "design.v").write_text(
        "module CgraTemplateRTL__abc123\n(\n  input logic clk\n);\nendmodule\n",
        encoding="utf-8",
    )
    prepare_openroad_files(
        tmp_path,
        platform_name="nangate45",
        constraint_file=sdc,
        config_file=cfg,
        verilog_dir=v_dir,
        orfs_flow_dir=orfs_dir,
        run_sv2v=False,
    )
    copied_sv = (orfs_dir / "designs" / "src" / "CgraTemplateRTL" / "CgraTemplateRTL.v").read_text(encoding="utf-8")
    assert copied_sv.startswith("module CgraTemplateRTL\n(\n  input logic clk\n")

    # Calling prepare_openroad_files again with identical inputs must preserve mtimes
    # so ORFS `make` reuses an existing `1_synth.v` from Report Area/Power.
    rtl_dst = orfs_dir / "designs" / "src" / "CgraTemplateRTL" / "CgraTemplateRTL.v"
    cfg_dst = orfs_dir / "designs" / "nangate45" / "CgraTemplateRTL" / "config.mk"
    old_mtime = rtl_dst.stat().st_mtime - 60.0
    os.utime(rtl_dst, (old_mtime, old_mtime))
    os.utime(cfg_dst, (old_mtime, old_mtime))
    prepare_openroad_files(
        tmp_path,
        platform_name="nangate45",
        constraint_file=sdc,
        config_file=cfg,
        verilog_dir=v_dir,
        orfs_flow_dir=orfs_dir,
        run_sv2v=False,
    )
    assert abs(rtl_dst.stat().st_mtime - old_mtime) < 1e-3
    assert abs(cfg_dst.stat().st_mtime - old_mtime) < 1e-3

    # When run_sv2v=True is requested but sv2v is missing, keep slang intact.
    cfg_slang = tmp_path / "config_slang.mk"
    cfg_slang.write_text(
        "export PLATFORM = asap7\nexport SYNTH_HDL_FRONTEND = slang\n",
        encoding="utf-8",
    )
    dst_cfg_no_sv2v = prepare_openroad_files(
        tmp_path,
        platform_name="nangate45",
        constraint_file=sdc,
        config_file=cfg_slang,
        verilog_dir=v_dir,
        orfs_flow_dir=orfs_dir,
        run_sv2v=True,
    )
    assert "SYNTH_HDL_FRONTEND = slang" in dst_cfg_no_sv2v.read_text(encoding="utf-8")

    # Once sv2v is present and runs, SYNTH_HDL_FRONTEND must be cleared.
    fake_sv2v = tmp_path / "tools" / "sv2v" / "bin" / "sv2v"
    fake_sv2v.parent.mkdir(parents=True, exist_ok=True)
    fake_sv2v.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_sv2v.chmod(0o755)
    dst_cfg_sv2v = prepare_openroad_files(
        tmp_path,
        platform_name="nangate45",
        constraint_file=sdc,
        config_file=cfg_slang,
        verilog_dir=v_dir,
        orfs_flow_dir=orfs_dir,
        run_sv2v=True,
    )
    sv2v_cfg_text = dst_cfg_sv2v.read_text(encoding="utf-8")
    assert "export SYNTH_HDL_FRONTEND =\n" in sv2v_cfg_text
    assert "SYNTH_HDL_FRONTEND = slang" not in sv2v_cfg_text


def _grid_arch(rows: int, cols: int, topology: str, connections: list[dict]) -> dict:
    return {
        "architecture": {
            "CGRAs": [{
                "x": 0, "y": 0, "perCgraRows": rows, "perCgraColumns": cols,
                "intraTopology": topology,
                "PEs": [{"id": f"pe-{x}-{y}", "x": x, "y": y} for y in range(rows) for x in range(cols)],
            }],
            "PEConnections": connections,
        }
    }


def _conn(src: tuple[int, int], dst: tuple[int, int], bidirectional: bool = True) -> dict:
    return {
        "source": {"peId": f"pe-{src[0]}-{src[1]}", "direction": "multi_hop"},
        "destination": {"peId": f"pe-{dst[0]}-{dst[1]}", "direction": "multi_hop"},
        "bidirectional": bidirectional,
    }


def test_multi_hop_links_are_exported_to_neura_and_vectorcgra():
    arch = _grid_arch(3, 3, "Mesh", [_conn((0, 0), (2, 0)), _conn((0, 1), (2, 1), bidirectional=False)])

    neura = portal_arch_to_neura_yaml(arch)
    links = {(ov["src_tile_x"], ov["src_tile_y"], ov["dst_tile_x"], ov["dst_tile_y"]): ov["existence"]
             for ov in neura["link_overrides"]}
    assert links == {(0, 0, 2, 0): True, (2, 0, 0, 0): True, (0, 1, 2, 1): True}

    vcgra = portal_arch_to_vector_cgra_yaml(arch)
    assert vcgra["cgra_defaults"]["base_topology"] == "mesh"
    assert len(vcgra["link_overrides"]) == 3
    assert portal_arch_to_vector_cgra_yaml(_grid_arch(3, 3, "King_Mesh", []))["cgra_defaults"]["base_topology"] == "king_mesh"


def test_too_many_links_on_a_tile_is_rejected_at_export():
    # Mesh corner (0,0) of a 4x4: E and N are used and W/S are reserved, so
    # four multi-hop links fill its 8 ports and a fifth one does not fit.
    multi_hops = [_conn((0, 0), (2, 0)), _conn((0, 0), (0, 2)), _conn((0, 0), (2, 2)), _conn((0, 0), (3, 3))]
    portal_arch_to_neura_yaml(_grid_arch(4, 4, "Mesh", multi_hops))

    arch = _grid_arch(4, 4, "Mesh", multi_hops + [_conn((0, 0), (2, 1))])
    for convert in (portal_arch_to_neura_yaml, portal_arch_to_vector_cgra_yaml):
        with pytest.raises(ValueError, match=r"Tile \(0, 0\) needs 9 ports"):
            convert(arch)


def test_port_limit_comes_from_the_architecture():
    # Both yamls carry the limit, 8 by default.
    arch = _grid_arch(4, 4, "Mesh", [_conn((0, 0), (2, 0)), _conn((0, 0), (0, 2))])
    assert portal_arch_to_neura_yaml(arch)["per_cgra_defaults"]["max_ports_per_tile"] == 8
    assert portal_arch_to_vector_cgra_yaml(arch)["cgra_defaults"]["max_ports_per_tile"] == 8

    # maxPortsPerTile: 6 lets the mesh corner take two multi-hop links, not three.
    arch["architecture"]["maxPortsPerTile"] = 6
    assert portal_arch_to_neura_yaml(arch)["per_cgra_defaults"]["max_ports_per_tile"] == 6
    assert portal_arch_to_vector_cgra_yaml(arch)["cgra_defaults"]["max_ports_per_tile"] == 6
    arch["architecture"]["PEConnections"].append(_conn((0, 0), (2, 2)))
    for convert in (portal_arch_to_neura_yaml, portal_arch_to_vector_cgra_yaml):
        with pytest.raises(ValueError, match=r"Tile \(0, 0\) needs 7 ports, but a tile has 6"):
            convert(arch)

    # VectorCGRA tiles have at most 8 ports.
    for bad in (0, 9, "8", True):
        arch = _grid_arch(3, 3, "Mesh", [])
        arch["architecture"]["maxPortsPerTile"] = bad
        with pytest.raises(ValueError, match=r"maxPortsPerTile is .* 1 to 8 ports"):
            portal_arch_to_neura_yaml(arch)


def test_multi_hop_link_to_a_disabled_tile_is_left_out():
    # Draw (0,0) -> (2,0), then disable (2,0). VectorCGRA cannot add a link to
    # a disabled tile and Neura drops it, so neither yaml carries it.
    arch = _grid_arch(3, 3, "Mesh", [_conn((0, 0), (2, 0))])
    for pe in arch["architecture"]["CGRAs"][0]["PEs"]:
        if (pe["x"], pe["y"]) == (2, 0):
            pe["disabled"] = True
    for convert in (portal_arch_to_neura_yaml, portal_arch_to_vector_cgra_yaml):
        assert [ov for ov in convert(arch).get("link_overrides", []) if ov["existence"]] == []


def test_port_limit_checks_cgras_the_ui_does_not_list():
    # 3x3 king mesh, limit 6: the listed CGRA turns off two diagonals of the
    # center, so it fits. The second CGRA of the 1x2 grid is built from the
    # defaults, keeps all eight links on its center, and must be rejected.
    def off(a, b):
        return dict(_conn(a, b), disabled=True)

    arch = _grid_arch(3, 3, "King_Mesh", [off((1, 1), (0, 0)), off((1, 1), (2, 2))])
    arch["architecture"].update(maxPortsPerTile=6, multiCgraRows=1, multiCgraColumns=2)
    portal_arch_to_neura_yaml(arch)
    with pytest.raises(ValueError, match=r"CGRA \(1, 0\) Tile \(1, 1\) needs 8 ports, but a tile has 6"):
        portal_arch_to_vector_cgra_yaml(arch)

    arch["architecture"]["multiCgraColumns"] = 1
    portal_arch_to_vector_cgra_yaml(arch)


def test_tile_ports_use_each_cgra_size():
    # Corner (3,3) of a 4x4 king mesh uses W, S, SW and two reserved ports, so a
    # multi-hop link to (0,0) fits. Checked as a 5x5 tile it would need 9 ports.
    def cgra(cx: int, size: int, prefix: str) -> dict:
        return {
            "x": cx, "y": 0, "perCgraRows": size, "perCgraColumns": size, "intraTopology": "King_Mesh",
            "PEs": [{"id": f"{prefix}-{x}-{y}", "x": x, "y": y} for y in range(size) for x in range(size)],
        }

    link = {
        "source": {"peId": "b-3-3", "direction": "multi_hop"},
        "destination": {"peId": "b-0-0", "direction": "multi_hop"},
        "bidirectional": True,
    }
    arch = {"architecture": {"CGRAs": [cgra(0, 5, "a"), cgra(1, 4, "b")], "PEConnections": [link]}}
    vcgra = portal_arch_to_vector_cgra_yaml(arch)
    assert vcgra["cgra_overrides"] == [{"cgra_x": 1, "cgra_y": 0, "rows": 4, "columns": 4}]


def test_ring_counts_as_mesh_in_both_exporters():
    # A 5x5 ring is a mesh in VectorCGRA, so the center tile has four base
    # ports and five multi-hop links make nine, for both exporters.
    five = [_conn((2, 2), d, bidirectional=False) for d in [(0, 0), (4, 0), (0, 4), (4, 4), (0, 2)]]
    for convert in (portal_arch_to_neura_yaml, portal_arch_to_vector_cgra_yaml):
        with pytest.raises(ValueError, match=r"Tile \(2, 2\) needs 9 ports"):
            convert(_grid_arch(5, 5, "Ring", five))
        convert(_grid_arch(5, 5, "Ring", five[:4]))
