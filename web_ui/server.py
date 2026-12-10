"""Local offline HTTP server for CGRA-Flow Web UI (stdlib only, zero cloud dependencies)."""

from __future__ import annotations

import argparse
import json
import mimetypes
import os
import re
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional
from urllib.parse import parse_qs, urlparse

from ai_assistant import AI_PROVIDERS, aiChatConfig, call_ai_api, extract_cgra_config
from web_ui.jobs import JobManager
from web_ui.portal_backend import PortalBackend
from web_ui.state import WorkspaceState

REPO_ROOT = Path(__file__).resolve().parent.parent
STATIC_DIR = Path(__file__).resolve().parent / "static"


def _discover_files(repo_root: Path) -> dict[str, Any]:
    """Lists built-in C/C++ benchmarks, SDC/MK configs, and OpenROAD platforms."""
    benchmarks: list[dict[str, str]] = []
    seen: set[str] = set()

    def _add_bench(path: Path, group: str) -> None:
        resolved = str(path.resolve())
        if resolved in seen or not path.is_file():
            return
        seen.add(resolved)
        rel = str(path.relative_to(repo_root))
        benchmarks.append({"label": f"[{group}] {rel}", "path": resolved, "group": group})

    if (repo_root / "fir.cpp").is_file():
        _add_bench(repo_root / "fir.cpp", "Built-in")

    df_bench = repo_root / "dataflow" / "test" / "benchmark"
    if df_bench.is_dir():
        for ext in ("*.cpp", "*.c"):
            for p in sorted(df_bench.rglob(ext))[:60]:
                _add_bench(p, "Neura")

    cgra_bench = repo_root / "CGRA-Benchmark"
    if cgra_bench.is_dir():
        for ext in ("*.cpp", "*.c"):
            for p in sorted(cgra_bench.rglob(ext))[:60]:
                _add_bench(p, "CGRA-Benchmark")

    uploads_dir = repo_root / "build" / "web_ui" / "uploads"
    if uploads_dir.is_dir():
        for ext in ("*.cpp", "*.c"):
            for p in sorted(uploads_dir.glob(ext)):
                _add_bench(p, "Uploaded")

    sdc_files = [str(p.resolve()) for p in sorted((repo_root / "docker").glob("*.sdc"))]
    mk_files = [str(p.resolve()) for p in sorted((repo_root / "docker").glob("*.mk"))]
    if uploads_dir.is_dir():
        sdc_files.extend(str(p.resolve()) for p in sorted(uploads_dir.glob("*.sdc")))
        mk_files.extend(str(p.resolve()) for p in sorted(uploads_dir.glob("*.mk")))

    platforms = ["nangate45", "sky130hd", "asap7", "gf180"]
    orfs_platforms = repo_root / "tools" / "OpenROAD-flow-scripts" / "flow" / "platforms"
    if orfs_platforms.is_dir():
        found = sorted(
            d.name for d in orfs_platforms.iterdir() if d.is_dir() and not d.name.startswith(".") and d.name != "common"
        )
        if found:
            platforms = found

    return {
        "benchmarks": benchmarks,
        "sdc_files": sdc_files,
        "mk_files": mk_files,
        "platforms": platforms,
    }


def _safe_filename(name: str) -> str:
    base = Path(name).name
    cleaned = re.sub(r"[^A-Za-z0-9._-]", "_", base)
    return cleaned or "upload.txt"


class CGRAFlowApp:
    """Shared application container attached to the HTTP server."""

    def __init__(self, repo_root: Path = REPO_ROOT):
        self.repo_root = Path(repo_root).resolve()
        self.state = WorkspaceState(self.repo_root)
        self.jobs = JobManager(self.state)
        self.portal = PortalBackend(self.repo_root)
        self.chat_history: list[dict[str, Any]] = []


def make_handler(app: CGRAFlowApp, static_dir: Path = STATIC_DIR) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            if os.environ.get("CGRA_WEB_UI_DEBUG") == "1":
                super().log_message(format, *args)

        def _send_json(self, data: Any, status: int = HTTPStatus.OK) -> None:
            body = json.dumps(data).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _send_text(self, text: str, content_type: str = "text/plain; charset=utf-8", status: int = HTTPStatus.OK) -> None:
            body = text.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or 0)
            if length <= 0:
                return {}
            raw = self.rfile.read(length)
            return json.loads(raw.decode("utf-8"))

        def _serve_static(self, rel_path: str) -> None:
            clean = rel_path.lstrip("/") or "index.html"
            target = (static_dir / clean).resolve()
            if not str(target).startswith(str(static_dir.resolve())) or not target.is_file():
                target = static_dir / "index.html"
            if not target.is_file():
                self._send_text(
                    "Frontend bundle not built. Run `npm --prefix web_ui/frontend run build`.",
                    status=HTTPStatus.NOT_FOUND,
                )
                return
            mime, _ = mimetypes.guess_type(str(target))
            data = target.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", mime or "application/octet-stream")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)

            try:
                if path == "/api/health":
                    self._send_json({"ok": True, "repo_root": str(app.repo_root)})
                    return
                if path == "/api/state":
                    self._send_json(app.state.to_dict())
                    return
                if path == "/api/files":
                    self._send_json(_discover_files(app.repo_root))
                    return
                if path == "/api/arch-yaml":
                    fmt = (qs.get("format", ["vector"])[0] or "vector").lower()
                    if fmt == "neura":
                        cgra_id_raw = qs.get("cgra_id", [None])[0]
                        cid = int(cgra_id_raw) if cgra_id_raw is not None else None
                        yaml_text = app.state.build_neura_arch_yaml(cid)
                    else:
                        yaml_text = app.state.build_vector_arch_yaml()
                    self._send_json({"format": fmt, "yaml": yaml_text})
                    return
                if path == "/api/jobs/current":
                    self._send_json({"current": app.jobs.get_current(), "recent": app.jobs.list_recent(8)})
                    return
                if path.startswith("/api/jobs/"):
                    jid = path.split("/api/jobs/", 1)[1]
                    job = app.jobs.get_job(jid)
                    if job is None:
                        self._send_json({"error": "Job not found"}, status=HTTPStatus.NOT_FOUND)
                        return
                    self._send_json(job)
                    return
                if path == "/api/artifact":
                    raw_p = qs.get("path", [""])[0]
                    if not raw_p:
                        self._send_json({"error": "Missing path"}, status=HTTPStatus.BAD_REQUEST)
                        return
                    target = Path(raw_p).resolve()
                    allowed_roots = [
                        app.repo_root,
                        (app.repo_root / "tools" / "OpenROAD-flow-scripts").resolve(),
                    ]
                    if not any(str(target).startswith(str(r)) for r in allowed_roots) or not target.is_file():
                        self._send_json({"error": "Artifact not accessible"}, status=HTTPStatus.NOT_FOUND)
                        return
                    mime, _ = mimetypes.guess_type(str(target))
                    data = target.read_bytes()
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", mime or "application/octet-stream")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                if path == "/api/ai/config":
                    providers = {
                        name: {
                            "models": cfg["models"],
                            "env_key": cfg["env_key"],
                            "has_env_key": bool(os.environ.get(cfg["env_key"])),
                        }
                        for name, cfg in AI_PROVIDERS.items()
                    }
                    self._send_json({"providers": providers, "history": app.chat_history})
                    return

                if path.startswith("/api/storage/"):
                    rest = path[len("/api/storage/") :]
                    parts = rest.split("/", 1)
                    if len(parts) != 2:
                        self._send_json({"error": "Invalid storage path"}, status=HTTPStatus.BAD_REQUEST)
                        return
                    target = app.portal.resolve_storage_file(parts[0], parts[1])
                    if target is None:
                        self._send_json({"error": "Storage object not found"}, status=HTTPStatus.NOT_FOUND)
                        return
                    mime, _ = mimetypes.guess_type(str(target))
                    if target.suffix == ".json":
                        mime = "application/json; charset=utf-8"
                    elif target.suffix == ".v":
                        mime = "text/plain; charset=utf-8"
                    data = target.read_bytes()
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", mime or "application/octet-stream")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return

                self._serve_static(path)
            except Exception as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.INTERNAL_SERVER_ERROR)

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path

            try:
                body = self._read_json()

                if path == "/api/db/query":
                    self._send_json({"data": app.portal.query(body)})
                    return
                if path == "/api/multi-cgra":
                    self._send_json(app.state.update_multi_cgra(body))
                    return
                if path == "/api/cgra":
                    self._send_json(app.state.update_cgra(body))
                    return
                if path == "/api/cgra/reset":
                    self._send_json(app.state.reset_cgra())
                    return
                if path == "/api/tile":
                    self._send_json(app.state.update_tile(body))
                    return
                if path == "/api/link":
                    self._send_json(app.state.update_link(body))
                    return
                if path == "/api/spm":
                    self._send_json(app.state.update_spm(body))
                    return
                if path == "/api/upload":
                    fname = _safe_filename(str(body.get("filename", "upload.cpp")))
                    content = str(body.get("content", ""))
                    uploads_dir = app.repo_root / "build" / "web_ui" / "uploads"
                    uploads_dir.mkdir(parents=True, exist_ok=True)
                    dst = uploads_dir / fname
                    dst.write_text(content, encoding="utf-8")
                    self._send_json({"path": str(dst), "filename": fname})
                    return
                if path == "/api/mapping/compile":
                    res = app.jobs.compile_app(str(body.get("app_path", app.state.app_path)))
                    self._send_json(res)
                    return
                if path == "/api/mapping/dfg":
                    res = app.jobs.extract_dfg(str(body.get("kernel_name", app.state.selected_kernel)))
                    self._send_json(res)
                    return
                if path == "/api/mapping/run":
                    job = app.jobs.start_map_job(
                        kernel_name=body.get("kernel_name"),
                        strategy=body.get("strategy"),
                        target_cgra_id=body.get("target_cgra_id"),
                    )
                    self._send_json(job)
                    return
                if path == "/api/verify/test":
                    self._send_json(app.jobs.start_rtl_test_job())
                    return
                if path == "/api/verify/verilog":
                    self._send_json(app.jobs.start_verilog_job())
                    return
                if path == "/api/verify/synthesize":
                    self._send_json(app.jobs.start_synthesize_job())
                    return
                if path == "/api/layout/run":
                    self._send_json(
                        app.jobs.start_layout_job(
                            platform=body.get("platform"),
                            constraint_file=body.get("constraint_file"),
                            config_file=body.get("config_file"),
                        )
                    )
                    return
                if path == "/api/jobs/terminate":
                    self._send_json(app.jobs.terminate_active())
                    return
                if path == "/api/ai/clear":
                    app.chat_history.clear()
                    aiChatConfig["chat_history"].clear()
                    self._send_json({"ok": True})
                    return
                if path == "/api/ai/chat":
                    provider = str(body.get("provider", "OpenAI"))
                    model = str(body.get("model", "gpt-4o-mini"))
                    api_key = str(body.get("api_key", "")).strip()
                    message = str(body.get("message", "")).strip()
                    if not message:
                        self._send_json({"error": "Message is empty"}, status=HTTPStatus.BAD_REQUEST)
                        return
                    if not api_key and provider in AI_PROVIDERS:
                        api_key = os.environ.get(AI_PROVIDERS[provider]["env_key"], "")
                    if not api_key:
                        self._send_json(
                            {"error": f"No API key configured for {provider}. Enter it in the AI panel or set {AI_PROVIDERS.get(provider, {}).get('env_key', 'API_KEY')}."},
                            status=HTTPStatus.BAD_REQUEST,
                        )
                        return

                    aiChatConfig["provider"] = provider
                    aiChatConfig["model"] = model
                    aiChatConfig["api_key"] = api_key
                    result_box: dict[str, Any] = {}

                    def _cb(resp_text: Optional[str], err_text: Optional[str]) -> None:
                        result_box["reply"] = resp_text
                        result_box["error"] = err_text

                    call_ai_api(message, _cb)
                    if result_box.get("error"):
                        self._send_json({"error": result_box["error"]}, status=HTTPStatus.BAD_REQUEST)
                        return
                    reply = result_box.get("reply") or ""
                    parsed_cfg = extract_cgra_config(reply)
                    app.chat_history.append({"role": "user", "content": message})
                    app.chat_history.append({"role": "assistant", "content": reply, "configs": parsed_cfg})
                    self._send_json({"reply": reply, "configs": parsed_cfg, "history": app.chat_history})
                    return
                if path == "/api/ai/apply-config":
                    cfg = body.get("config")
                    if not isinstance(cfg, dict):
                        self._send_json({"error": "Missing config dict"}, status=HTTPStatus.BAD_REQUEST)
                        return
                    self._send_json(app.state.apply_ai_config(cfg))
                    return

                self._send_json({"error": f"Unknown endpoint: {path}"}, status=HTTPStatus.NOT_FOUND)
            except (ValueError, FileNotFoundError, RuntimeError) as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            except Exception as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.INTERNAL_SERVER_ERROR)

    return Handler


def create_server(host: str = "0.0.0.0", port: int = 8080, repo_root: Path = REPO_ROOT) -> ThreadingHTTPServer:
    app = CGRAFlowApp(repo_root=repo_root)
    handler_cls = make_handler(app, STATIC_DIR)
    server = ThreadingHTTPServer((host, port), handler_cls)
    server.app = app  # type: ignore[attr-defined]
    return server


def main(argv: Optional[list[str]] = None) -> None:
    parser = argparse.ArgumentParser(description="CGRA-Flow Local Offline Web UI Server")
    parser.add_argument("--host", default="0.0.0.0", help="Bind host (default: 0.0.0.0)")
    parser.add_argument("--port", type=int, default=8080, help="Bind port (default: 8080)")
    parser.add_argument("--open", action="store_true", help="Open browser automatically")
    args = parser.parse_args(argv)

    server = create_server(host=args.host, port=args.port)
    url = f"http://localhost:{args.port}"
    print(f"CGRA-Flow Local Web UI listening at {url}", flush=True)
    if args.open:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down CGRA-Flow Local Web UI...")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
