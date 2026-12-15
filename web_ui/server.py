"""Local offline HTTP server for CGRA-Flow Portal Web UI (stdlib only, zero cloud dependencies)."""

from __future__ import annotations

import argparse
import json
import mimetypes
import os
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlparse

from web_ui.mcp_server import CGRAFlowMCPServer
from web_ui.portal_backend import PortalBackend

REPO_ROOT = Path(__file__).resolve().parent.parent
STATIC_DIR = Path(__file__).resolve().parent / "static"
LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}


class CGRAFlowApp:
    """Shared application container attached to the HTTP server."""

    def __init__(self, repo_root: Path = REPO_ROOT):
        self.repo_root = Path(repo_root).resolve()
        self.portal = PortalBackend(self.repo_root)
        self.mcp = CGRAFlowMCPServer(self.portal)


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
                body = b"Frontend bundle not built. Run `npm --prefix web_ui/frontend run build`."
                self.send_response(HTTPStatus.NOT_FOUND)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            mime, _ = mimetypes.guess_type(str(target))
            if target.suffix == ".json":
                mime = "application/json; charset=utf-8"
            data = target.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", mime or "application/octet-stream")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            host_err = self._check_host()
            if host_err:
                self._send_json({"error": host_err}, status=HTTPStatus.FORBIDDEN)
                return
            try:
                if path == "/api/health":
                    self._send_json({"ok": True, "repo_root": str(app.repo_root), "mcp": "/mcp"})
                    return
                if path == "/mcp":
                    self.send_response(HTTPStatus.METHOD_NOT_ALLOWED)
                    self.send_header("Allow", "POST, DELETE")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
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

        def _check_host(self) -> Optional[str]:
            # Reject non-loopback Host headers to block DNS rebinding; any port is allowed for Docker port remapping.
            req_host = (self.headers.get("Host") or "").strip()
            try:
                host_name = (urlparse(f"http://{req_host}").hostname or "").lower()
            except ValueError:
                return "Malformed Host header."
            if host_name not in LOOPBACK_HOSTS:
                return f"Host '{req_host}' rejected; open the UI via localhost or 127.0.0.1."
            return None

        def _check_post_csrf(self) -> Optional[str]:
            ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            if ctype != "application/json":
                return "Content-Type must be application/json."
            origin = self.headers.get("Origin")
            if origin:
                try:
                    parsed_origin = urlparse(origin)
                    origin_scheme = (parsed_origin.scheme or "").lower()
                    origin_hostname = (parsed_origin.hostname or "").lower()
                    origin_port = parsed_origin.port or (80 if origin_scheme == "http" else None)
                except ValueError:
                    return "Malformed Origin header."
                if origin_scheme != "http" or not origin_hostname or origin_port is None:
                    return f"Cross-origin POST rejected (Origin '{origin}')."
                req_host = (self.headers.get("Host") or "").strip()
                if req_host:
                    try:
                        parsed_host = urlparse(f"http://{req_host}")
                        host_name = (parsed_host.hostname or "").lower()
                        host_port = parsed_host.port or 80
                    except ValueError:
                        return "Malformed Host header."
                    if (origin_hostname, origin_port) != (host_name, host_port):
                        return f"Cross-origin POST rejected (Origin '{origin}' != Host '{req_host}')."
            return None

        def do_DELETE(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            host_err = self._check_host()
            if host_err:
                self._send_json({"error": host_err}, status=HTTPStatus.FORBIDDEN)
                return
            if path == "/mcp":
                self.send_response(HTTPStatus.NO_CONTENT)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self._send_json({"error": f"Unknown endpoint: {path}"}, status=HTTPStatus.NOT_FOUND)

        def do_POST(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            csrf_err = self._check_host() or self._check_post_csrf()
            if csrf_err:
                self._send_json({"error": csrf_err}, status=HTTPStatus.FORBIDDEN)
                return
            if path == "/mcp":
                try:
                    body = self._read_json()
                except json.JSONDecodeError as exc:
                    self._send_json(
                        CGRAFlowMCPServer._jsonrpc_error(None, -32700, f"Parse error: {exc}"),
                        status=HTTPStatus.BAD_REQUEST,
                    )
                    return
                resp = app.mcp.handle_message(body)
                if resp is None:
                    self.send_response(HTTPStatus.ACCEPTED)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self._send_json(resp)
                return
            try:
                body = self._read_json()
                if path == "/api/db/query":
                    self._send_json({"data": app.portal.query(body)})
                    return
                self._send_json({"error": f"Unknown endpoint: {path}"}, status=HTTPStatus.NOT_FOUND)
            except (ValueError, FileNotFoundError, RuntimeError) as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            except Exception as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.INTERNAL_SERVER_ERROR)

    return Handler


def create_server(host: str = "127.0.0.1", port: int = 8080, repo_root: Path = REPO_ROOT) -> ThreadingHTTPServer:
    app = CGRAFlowApp(repo_root=repo_root)
    handler_cls = make_handler(app, STATIC_DIR)
    server = ThreadingHTTPServer((host, port), handler_cls)
    server.app = app  # type: ignore[attr-defined]
    return server


def main(argv: Optional[list[str]] = None) -> None:
    parser = argparse.ArgumentParser(description="CGRA-Flow Local Offline Web UI Server")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8080, help="Bind port (default: 8080)")
    parser.add_argument("--open", action="store_true", help="Open browser automatically")
    args = parser.parse_args(argv)

    server = create_server(host=args.host, port=args.port)
    url = f"http://localhost:{args.port}"
    print(f"CGRA-Flow Local Web UI listening at {url} (MCP endpoint: {url}/mcp)", flush=True)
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
