"""Lightweight REST control plane and Prometheus metrics endpoint for lustre-cli."""

from __future__ import annotations

import json
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable
from urllib.parse import urlparse

from lustre_cli import __version__, benchmark, deploy, status, teardown, validate
from lustre_cli.history import get_recent_benchmarks, get_recent_runs
from lustre_cli.logging_util import get_logger
from lustre_cli.utils import CLIError

log = get_logger()


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _build_action_map() -> dict[str, Callable[[dict[str, Any]], None]]:
    return {
        "validate.basic": lambda _p: validate.cmd_basic(),
        "validate.stripe": lambda _p: validate.cmd_stripe(),
        "validate.integrity": lambda _p: validate.cmd_integrity(),
        "benchmark.run": lambda p: benchmark.cmd_run(
            runtime=p.get("runtime"),
            stripe_counts=p.get("stripes"),
            use_dd_fallback=bool(p.get("dd", False)),
        ),
        "deploy.mount": lambda _p: deploy.cmd_mount(),
        "deploy.unmount": lambda _p: deploy.cmd_unmount(),
        "teardown": lambda _p: teardown.cmd_teardown(),
    }


class JobManager:
    """Thread-safe async background job runner for storage operations."""

    def __init__(self, max_workers: int = 2) -> None:
        self._lock = threading.Lock()
        self._jobs: dict[str, dict[str, Any]] = {}
        self._executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="lustre-job")
        self._actions = _build_action_map()

    def allowed_actions(self) -> list[str]:
        return sorted(self._actions.keys())

    def submit(self, action: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        if action not in self._actions:
            raise ValueError(f"Unsupported action '{action}'. Allowed: {', '.join(self.allowed_actions())}")

        job_id = str(uuid.uuid4())
        record: dict[str, Any] = {
            "id": job_id,
            "action": action,
            "params": params or {},
            "status": "queued",
            "created_at": _utc_now(),
            "finished_at": None,
            "error": None,
        }
        with self._lock:
            self._jobs[job_id] = record

        self._executor.submit(self._run_job, job_id, action, params or {})
        return dict(record)

    def _run_job(self, job_id: str, action: str, params: dict[str, Any]) -> None:
        with self._lock:
            self._jobs[job_id]["status"] = "running"

        try:
            self._actions[action](params)
        except Exception as exc:
            with self._lock:
                self._jobs[job_id]["status"] = "failed"
                self._jobs[job_id]["error"] = str(exc)
                self._jobs[job_id]["finished_at"] = _utc_now()
            return

        with self._lock:
            self._jobs[job_id]["status"] = "completed"
            self._jobs[job_id]["finished_at"] = _utc_now()

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            job = self._jobs.get(job_id)
            return dict(job) if job is not None else None

    def list_jobs(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(j) for j in self._jobs.values()]

    def shutdown(self) -> None:
        self._executor.shutdown(wait=False)


_DEFAULT_JOBS = JobManager()


def dispatch_request(
    method: str,
    raw_path: str,
    body: dict[str, Any] | None = None,
    job_manager: JobManager | None = None,
) -> tuple[int, str, str]:
    """Framework-agnostic HTTP router returning (status_code, content_type, body)."""
    mgr = job_manager or _DEFAULT_JOBS
    path = urlparse(raw_path).path.rstrip("/") or "/"

    if method == "GET" and path == "/health":
        return 200, "application/json", json.dumps({"status": "ok", "version": __version__})

    if method == "GET" and path == "/metrics":
        prom_text = status.format_prometheus(status.collect_status())
        return 200, "text/plain; version=0.0.4; charset=utf-8", prom_text

    if method == "GET" and path == "/api/v1/status":
        return 200, "application/json", json.dumps(status.collect_status(), indent=2)

    if method == "GET" and path == "/api/v1/history":
        payload = {
            "command_runs": get_recent_runs(25),
            "benchmark_runs": get_recent_benchmarks(25),
        }
        return 200, "application/json", json.dumps(payload, indent=2)

    if method == "GET" and path == "/api/v1/jobs":
        return 200, "application/json", json.dumps({"jobs": mgr.list_jobs()}, indent=2)

    if method == "GET" and path.startswith("/api/v1/jobs/"):
        job_id = path.split("/api/v1/jobs/", 1)[1]
        job = mgr.get_job(job_id)
        if job is None:
            return 404, "application/json", json.dumps({"error": f"Job not found: {job_id}"})
        return 200, "application/json", json.dumps(job, indent=2)

    if method == "POST" and path == "/api/v1/jobs":
        data = body or {}
        action = data.get("action")
        if not action or not isinstance(action, str):
            return 400, "application/json", json.dumps({"error": "Missing required string field: 'action'"})
        try:
            job = mgr.submit(action, data.get("params"))
        except ValueError as exc:
            return 400, "application/json", json.dumps({"error": str(exc)})
        return 202, "application/json", json.dumps(job, indent=2)

    return 404, "application/json", json.dumps({"error": f"Not found: {method} {path}"})


def create_fastapi_app(job_manager: JobManager | None = None) -> Any:
    """Build a FastAPI application if fastapi is installed."""
    try:
        from fastapi import FastAPI, Request, Response
    except ImportError as exc:
        raise CLIError("FastAPI is not installed. Install with: pip install 'lustre-cli[api]'") from exc

    app = FastAPI(title="lustre-cli Control Plane", version=__version__)
    mgr = job_manager or _DEFAULT_JOBS

    @app.api_route("/{full_path:path}", methods=["GET", "POST"])
    async def _proxy(full_path: str, request: Request) -> Response:
        body: dict[str, Any] | None = None
        if request.method == "POST":
            try:
                body = await request.json()
            except Exception:
                body = None
        code, content_type, payload = dispatch_request(request.method, "/" + full_path, body, mgr)
        return Response(content=payload, status_code=code, media_type=content_type)

    return app


def _make_stdlib_handler(job_manager: JobManager) -> type[BaseHTTPRequestHandler]:
    class _Handler(BaseHTTPRequestHandler):
        def _handle(self, method: str) -> None:
            body: dict[str, Any] | None = None
            if method == "POST":
                length = int(self.headers.get("Content-Length", "0") or 0)
                if length > 0:
                    raw = self.rfile.read(length)
                    try:
                        body = json.loads(raw.decode("utf-8"))
                    except Exception:
                        self.send_response(400)
                        self.send_header("Content-Type", "application/json")
                        self.end_headers()
                        self.wfile.write(b'{"error": "Invalid JSON body"}')
                        return
            code, content_type, payload = dispatch_request(method, self.path, body, job_manager)
            encoded = payload.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def do_GET(self) -> None:
            self._handle("GET")

        def do_POST(self) -> None:
            self._handle("POST")

        def log_message(self, format: str, *args: Any) -> None:
            log.debug("HTTP %s", format % args)

    return _Handler


def cmd_serve(host: str = "127.0.0.1", port: int = 8080) -> None:
    """Start the REST control plane (FastAPI/uvicorn if available, else stdlib HTTP)."""
    try:
        import uvicorn  # type: ignore
        app = create_fastapi_app(_DEFAULT_JOBS)
        log.info("Starting FastAPI control plane on http://%s:%d", host, port)
        uvicorn.run(app, host=host, port=port, log_level="info")
        return
    except (ImportError, CLIError):
        pass

    server = ThreadingHTTPServer((host, port), _make_stdlib_handler(_DEFAULT_JOBS))
    log.info("Starting REST control plane on http://%s:%d (stdlib HTTP)", host, port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log.info("Shutting down control plane.")
    finally:
        server.server_close()
