"""Local HTTP server exposing OTA device and release management endpoints."""

import argparse
import base64
import binascii
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
from pathlib import Path
import sys
import threading
from typing import Any
from urllib.parse import parse_qs, urlparse
import hmac

from server.config import PROJECT_ROOT, ServerConfig
from server.dashboard import (
    DuplicateDeviceError,
    build_dashboard_payload,
    register_device_from_api,
    run_client_simulation,
    run_unittest_suite,
)
from server.db import DuplicateReleaseError, OTADatabase
from server.logic import (
    parse_version,
    select_next_release,
    validate_identifier,
    validate_rollout_percentage,
)

# Cap request bodies at 20 MiB to guard against malformed huge Content-Length headers.
MAX_BODY_BYTES = 20 * 1024 * 1024
STATIC_DIR = Path(__file__).resolve().parent / "static"
_STATIC_MIME_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
    ".json": "application/json; charset=utf-8",
}
_NON_EVENT_PATHS = {"/", "/index.html", "/favicon.ico", "/healthz", "/api/dashboard", "/api/admin/check"}


class _HTTPError(Exception):
    """Internal exception mapped cleanly to an HTTP JSON error response."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


def _configure_logger(name: str = "ota.server") -> logging.Logger:
    logger = logging.getLogger(name)
    if not logger.handlers:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    return logger


class OTAServer(ThreadingHTTPServer):
    """Threaded HTTP server holding shared DB, config, and structured logger."""

    # Allow rapid restarts on the same localhost port in tests and local development.
    allow_reuse_address = True

    def __init__(self, config: ServerConfig, logger: logging.Logger | None = None) -> None:
        self.config = config
        self.logger = logger or _configure_logger()
        self.db = OTADatabase(config.db_path, config.artifact_dir)
        self._test_lock = threading.Lock()
        self.last_test_run: dict[str, Any] | None = None
        if config.seed_on_empty:
            self.db.seed_if_empty(config.seed_artifacts_dir)
        super().__init__((config.host, config.port), OTARequestHandler)

    def server_close(self) -> None:
        """Shut down the socket and close the SQLite database cleanly."""
        try:
            super().server_close()
        finally:
            self.db.close()


class OTARequestHandler(BaseHTTPRequestHandler):
    """HTTP request handler implementing OTA endpoints with strict auth and validation."""

    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        # Suppress default stderr HTTP logs so credentials/headers are never leaked unexpectedly.
        return

    def _send_response(
        self, status: int, body: bytes = b"", content_type: str | None = None
    ) -> None:
        self.send_response(status)
        if content_type:
            self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        self._send_response(
            status,
            json.dumps(payload).encode("utf-8"),
            "application/json; charset=utf-8",
        )

    def _send_empty(self, status: int) -> None:
        self._send_response(status)

    def _send_bytes(self, status: int, data: bytes) -> None:
        self._send_response(status, data, "application/octet-stream")

    def _authenticate(self) -> tuple[str, dict[str, Any] | None]:
        """Validate Bearer token without ever logging the credential value."""
        header = self.headers.get("Authorization", "")
        parts = header.split(" ", 1)
        if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1].strip():
            raise _HTTPError(HTTPStatus.UNAUTHORIZED, "missing or malformed Authorization header")

        token = parts[1].strip()
        if hmac.compare_digest(token, self.server.config.admin_token):
            return ("admin", None)

        device = self.server.db.get_device_by_credential(token)
        if device is not None:
            return ("device", device)

        raise _HTTPError(HTTPStatus.UNAUTHORIZED, "invalid credentials")

    def _require_admin(self, context: dict[str, str | None] | None = None) -> None:
        role, caller = self._authenticate()
        if caller is not None and context is not None:
            context["device_id"] = caller["device_id"]
        if role != "admin":
            raise _HTTPError(HTTPStatus.FORBIDDEN, "admin credentials required")

    def _serve_static(self, rel_path: str) -> None:
        static_root = STATIC_DIR.resolve()
        candidate = (static_root / rel_path.lstrip("/")).resolve()
        if not candidate.is_relative_to(static_root) or not candidate.is_file():
            raise _HTTPError(HTTPStatus.NOT_FOUND, "static asset not found")
        mime = _STATIC_MIME_TYPES.get(candidate.suffix.lower(), "application/octet-stream")
        self._send_response(HTTPStatus.OK, candidate.read_bytes(), mime)

    def _local_server_url(self) -> str:
        host = self.server.config.host
        loopback = "127.0.0.1" if host in ("0.0.0.0", "::", "") else host
        port = int(self.server.server_address[1])
        return f"http://{loopback}:{port}"

    def _read_json_body(self) -> dict[str, Any]:
        raw_len = self.headers.get("Content-Length")
        if raw_len is None:
            raise _HTTPError(HTTPStatus.BAD_REQUEST, "missing Content-Length header")
        try:
            length = int(raw_len)
        except ValueError as exc:
            raise _HTTPError(HTTPStatus.BAD_REQUEST, "invalid Content-Length header") from exc

        if length <= 0 or length > MAX_BODY_BYTES:
            raise _HTTPError(HTTPStatus.BAD_REQUEST, "request body empty or exceeds size limit")

        raw_bytes = self.rfile.read(length)
        if len(raw_bytes) != length:
            raise _HTTPError(HTTPStatus.BAD_REQUEST, "incomplete request body")

        try:
            decoded = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise _HTTPError(HTTPStatus.BAD_REQUEST, "malformed JSON request body") from exc

        if not isinstance(decoded, dict):
            raise _HTTPError(HTTPStatus.BAD_REQUEST, "JSON body must be an object")
        return decoded

    def _log_event(
        self,
        method: str,
        path: str,
        status: int,
        result: str,
        device_id: str | None = None,
        release_id: str | None = None,
        error: str | None = None,
    ) -> None:
        fields = [f"method={method}", f"path={path}", f"status={status}", f"result={result}"]
        if device_id:
            fields.append(f"device_id={device_id}")
        if release_id:
            fields.append(f"release={release_id}")
        if error:
            fields.append(f"error={error!r}")
        level = logging.WARNING if status >= 400 else logging.INFO
        self.server.logger.log(level, " ".join(fields))
        if path not in _NON_EVENT_PATHS and not path.startswith("/static/"):
            try:
                self.server.db.record_event(
                    method=method,
                    path=path,
                    status=status,
                    result=result,
                    device_id=device_id,
                    release_id=release_id,
                    error=error,
                )
            except Exception:
                # Never let audit-log persistence break an HTTP response.
                pass

    def _handle_safely(self, method: str) -> None:
        parsed = urlparse(self.path)
        context: dict[str, str | None] = {"device_id": None, "release_id": None}
        try:
            if method == "GET":
                self._route_get(parsed, context)
            elif method == "POST":
                self._route_post(parsed, context)
            else:
                raise _HTTPError(HTTPStatus.METHOD_NOT_ALLOWED, f"method {method} not allowed")
        except _HTTPError as exc:
            self._send_json(exc.status, {"error": exc.message})
            self._log_event(
                method,
                parsed.path,
                exc.status,
                "rejected",
                device_id=context["device_id"],
                release_id=context["release_id"],
                error=exc.message,
            )
        except Exception as exc:
            # Keep server alive when unexpected errors happen on a single request.
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "internal server error"})
            self._log_event(
                method,
                parsed.path,
                HTTPStatus.INTERNAL_SERVER_ERROR,
                "error",
                device_id=context["device_id"],
                release_id=context["release_id"],
                error=str(exc),
            )

    def do_GET(self) -> None:
        self._handle_safely("GET")

    def do_POST(self) -> None:
        self._handle_safely("POST")

    def do_PUT(self) -> None:
        self._handle_safely("PUT")

    def do_DELETE(self) -> None:
        self._handle_safely("DELETE")

    def _route_get(self, parsed: Any, context: dict[str, str | None]) -> None:
        path = parsed.path
        if path in {"/", "/index.html"}:
            self._serve_static("index.html")
            return

        if path == "/favicon.ico":
            self._send_empty(HTTPStatus.NO_CONTENT)
            return

        if path.startswith("/static/"):
            self._serve_static(path[len("/static/") :])
            return

        if path == "/healthz":
            self._send_json(HTTPStatus.OK, {"status": "ok"})
            self._log_event("GET", path, HTTPStatus.OK, "healthy")
            return

        if path == "/api/dashboard":
            payload = build_dashboard_payload(
                self.server.db,
                self.server.config,
                PROJECT_ROOT,
                self.server.last_test_run,
            )
            self._send_json(HTTPStatus.OK, payload)
            return

        if path == "/api/admin/check":
            self._require_admin(context)
            self._send_json(HTTPStatus.OK, {"authorized": True})
            return

        if path == "/device/next":
            self._handle_device_next(parsed, context)
            return

        if path.startswith("/artifacts/"):
            self._handle_artifact_download(path, context)
            return

        raise _HTTPError(HTTPStatus.NOT_FOUND, "endpoint not found")

    def _route_post(self, parsed: Any, context: dict[str, str | None]) -> None:
        path = parsed.path
        if path == "/releases":
            self._handle_create_release(context)
            return

        if path == "/device/status":
            self._handle_device_status(context)
            return

        if path == "/api/devices":
            self._handle_register_device(context)
            return

        if path == "/api/simulate-client":
            self._handle_simulate_client(context)
            return

        if path == "/api/tests/run":
            self._handle_run_tests(context)
            return

        raise _HTTPError(HTTPStatus.NOT_FOUND, "endpoint not found")

    def _handle_device_next(self, parsed: Any, context: dict[str, str | None]) -> None:
        role, caller = self._authenticate()
        if role != "device" or caller is None:
            raise _HTTPError(HTTPStatus.FORBIDDEN, "device credential required")

        context["device_id"] = caller["device_id"]
        query = parse_qs(parsed.query)
        requested_ids = query.get("device_id", [])
        if not requested_ids or not requested_ids[0].strip():
            raise _HTTPError(HTTPStatus.BAD_REQUEST, "missing required query parameter: device_id")

        requested_id = requested_ids[0].strip()
        if requested_id != caller["device_id"]:
            raise _HTTPError(HTTPStatus.FORBIDDEN, "caller does not own requested device_id")

        # Always rely on stored DB tenant/model; ignore any device-supplied query overrides.
        releases = self.server.db.list_releases_for_device(caller["tenant"], caller["model"])
        selected = select_next_release(caller, releases)
        if selected is None:
            self._send_empty(HTTPStatus.NO_CONTENT)
            self._log_event(
                "GET",
                "/device/next",
                HTTPStatus.NO_CONTENT,
                "no_update",
                device_id=caller["device_id"],
            )
            return

        rel_id = f"{selected['tenant']}/{selected['model']}/{selected['version']}"
        context["release_id"] = rel_id
        payload = {
            "device_id": caller["device_id"],
            "tenant": caller["tenant"],
            "model": caller["model"],
            "version": selected["version"],
            "sha256": selected["sha256"],
            "size_bytes": selected["size_bytes"],
            "rollout_percentage": selected["rollout_percentage"],
            "download_url": f"/artifacts/{selected['tenant']}/{selected['model']}/{selected['version']}",
        }
        self._send_json(HTTPStatus.OK, payload)
        self._log_event(
            "GET",
            "/device/next",
            HTTPStatus.OK,
            "update_offered",
            device_id=caller["device_id"],
            release_id=rel_id,
        )

    def _handle_artifact_download(self, path: str, context: dict[str, str | None]) -> None:
        role, caller = self._authenticate()
        if caller is not None:
            context["device_id"] = caller["device_id"]

        parts = path[len("/artifacts/") :].split("/")
        if len(parts) != 3:
            raise _HTTPError(HTTPStatus.NOT_FOUND, "artifact not found")

        try:
            tenant = validate_identifier(parts[0], "tenant")
            model = validate_identifier(parts[1], "model")
            parse_version(parts[2])
            version = parts[2]
        except ValueError as exc:
            raise _HTTPError(HTTPStatus.NOT_FOUND, "artifact not found") from exc

        rel_id = f"{tenant}/{model}/{version}"
        context["release_id"] = rel_id

        if role == "device" and caller is not None:
            # Restrict devices to artifacts matching their own registered tenant and model.
            if caller["tenant"] != tenant or caller["model"] != model:
                raise _HTTPError(HTTPStatus.FORBIDDEN, "device not authorized for this release")

        release = self.server.db.get_release(tenant, model, version)
        if release is None:
            raise _HTTPError(HTTPStatus.NOT_FOUND, "release not found")

        artifact_root = self.server.config.artifact_dir.resolve()
        artifact_path = (artifact_root / release["artifact_location"]).resolve()
        if not artifact_path.is_relative_to(artifact_root) or not artifact_path.is_file():
            raise _HTTPError(HTTPStatus.NOT_FOUND, "artifact file missing")

        data = artifact_path.read_bytes()
        self._send_bytes(HTTPStatus.OK, data)
        self._log_event(
            "GET",
            path,
            HTTPStatus.OK,
            "artifact_served",
            device_id=context["device_id"],
            release_id=rel_id,
        )

    def _handle_create_release(self, context: dict[str, str | None]) -> None:
        self._require_admin(context)

        body = self._read_json_body()
        try:
            tenant = validate_identifier(body.get("tenant"), "tenant")
            model = validate_identifier(body.get("model"), "model")
            version_raw = body.get("version")
            parse_version(version_raw)
            version = str(version_raw)
            rollout_pct = validate_rollout_percentage(body.get("rollout_percentage"))
        except ValueError as exc:
            raise _HTTPError(HTTPStatus.BAD_REQUEST, str(exc)) from exc

        has_b64 = "artifact_b64" in body
        has_text = "artifact_text" in body
        if has_b64 == has_text:
            raise _HTTPError(
                HTTPStatus.BAD_REQUEST,
                "provide exactly one of 'artifact_b64' or 'artifact_text'",
            )

        if has_b64:
            raw_b64 = body["artifact_b64"]
            if not isinstance(raw_b64, str):
                raise _HTTPError(HTTPStatus.BAD_REQUEST, "artifact_b64 must be a string")
            try:
                artifact_bytes = base64.b64decode(raw_b64, validate=True)
            except binascii.Error as exc:
                raise _HTTPError(HTTPStatus.BAD_REQUEST, "invalid base64 in artifact_b64") from exc
        else:
            raw_text = body["artifact_text"]
            if not isinstance(raw_text, str):
                raise _HTTPError(HTTPStatus.BAD_REQUEST, "artifact_text must be a string")
            artifact_bytes = raw_text.encode("utf-8")

        if not artifact_bytes:
            raise _HTTPError(HTTPStatus.BAD_REQUEST, "artifact payload cannot be empty")

        rel_id = f"{tenant}/{model}/{version}"
        context["release_id"] = rel_id
        try:
            created = self.server.db.create_release(
                tenant=tenant,
                model=model,
                version=version,
                rollout_percentage=rollout_pct,
                artifact_bytes=artifact_bytes,
            )
        except DuplicateReleaseError as exc:
            raise _HTTPError(HTTPStatus.CONFLICT, str(exc)) from exc

        response_body = {
            **created,
            "download_url": f"/artifacts/{tenant}/{model}/{version}",
        }
        self._send_json(HTTPStatus.CREATED, response_body)
        self._log_event(
            "POST",
            "/releases",
            HTTPStatus.CREATED,
            "release_created",
            release_id=rel_id,
        )

    def _handle_device_status(self, context: dict[str, str | None]) -> None:
        role, caller = self._authenticate()
        if role != "device" or caller is None:
            raise _HTTPError(HTTPStatus.FORBIDDEN, "device credential required")

        context["device_id"] = caller["device_id"]
        body = self._read_json_body()

        device_id = body.get("device_id")
        if not isinstance(device_id, str) or not device_id.strip():
            raise _HTTPError(HTTPStatus.BAD_REQUEST, "missing or invalid device_id")
        if device_id.strip() != caller["device_id"]:
            raise _HTTPError(HTTPStatus.FORBIDDEN, "caller does not own requested device_id")

        version_raw = body.get("version")
        try:
            parse_version(version_raw)
        except ValueError as exc:
            raise _HTTPError(HTTPStatus.BAD_REQUEST, str(exc)) from exc
        version = str(version_raw)

        status = body.get("status")
        if status not in {"installed", "failed"}:
            raise _HTTPError(HTTPStatus.BAD_REQUEST, "status must be 'installed' or 'failed'")

        # Never allow device status reports to alter stored tenant or model identity.
        if status == "installed":
            updated = self.server.db.update_device_version(caller["device_id"], version)
            current_version = updated["current_version"] if updated else version
        else:
            current_version = caller["current_version"]

        self._send_json(
            HTTPStatus.OK,
            {
                "device_id": caller["device_id"],
                "tenant": caller["tenant"],
                "model": caller["model"],
                "current_version": current_version,
                "status": status,
            },
        )
        self._log_event(
            "POST",
            "/device/status",
            HTTPStatus.OK,
            f"status_{status}",
            device_id=caller["device_id"],
            release_id=f"{caller['tenant']}/{caller['model']}/{version}",
        )

    def _handle_register_device(self, context: dict[str, str | None]) -> None:
        self._require_admin(context)
        body = self._read_json_body()
        try:
            created = register_device_from_api(self.server.db, body)
        except DuplicateDeviceError as exc:
            raise _HTTPError(HTTPStatus.CONFLICT, str(exc)) from exc
        except ValueError as exc:
            raise _HTTPError(HTTPStatus.BAD_REQUEST, str(exc)) from exc

        context["device_id"] = created["device_id"]
        self._send_json(HTTPStatus.CREATED, created)
        self._log_event(
            "POST",
            "/api/devices",
            HTTPStatus.CREATED,
            "device_registered",
            device_id=created["device_id"],
        )

    def _handle_simulate_client(self, context: dict[str, str | None]) -> None:
        self._require_admin(context)
        body = self._read_json_body()
        try:
            sim_result = run_client_simulation(
                server_url=self._local_server_url(),
                work_dir_root=self.server.config.work_dir,
                payload=body,
            )
        except ValueError as exc:
            raise _HTTPError(HTTPStatus.BAD_REQUEST, str(exc)) from exc

        context["device_id"] = sim_result["device_id"]
        self._send_json(HTTPStatus.OK, sim_result)
        self._log_event(
            "POST",
            "/api/simulate-client",
            HTTPStatus.OK,
            f"sim_{sim_result['outcome']}",
            device_id=sim_result["device_id"],
            release_id=sim_result["version"],
        )

    def _handle_run_tests(self, context: dict[str, str | None]) -> None:
        self._require_admin(context)
        with self.server._test_lock:
            result = run_unittest_suite(PROJECT_ROOT)
            self.server.last_test_run = result

        self._send_json(HTTPStatus.OK, result)
        self._log_event(
            "POST",
            "/api/tests/run",
            HTTPStatus.OK,
            "tests_passed" if result["passed"] else "tests_failed",
        )


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint to run the local OTA server."""
    parser = argparse.ArgumentParser(description="Run the local OTA HTTP server.")
    parser.add_argument("--host", default="127.0.0.1", help="Bind address (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8000, help="Bind port (default: 8000)")
    parser.add_argument(
        "--db-path",
        type=Path,
        default=ServerConfig.db_path,
        help="Path to SQLite database file",
    )
    parser.add_argument(
        "--artifact-dir",
        type=Path,
        default=ServerConfig.artifact_dir,
        help="Directory for stored release artifacts",
    )
    parser.add_argument(
        "--work-dir",
        type=Path,
        default=ServerConfig.work_dir,
        help="Root directory for simulated client device workdirs",
    )
    parser.add_argument(
        "--admin-token",
        default=ServerConfig.admin_token,
        help="Test-only admin Bearer token for POST /releases",
    )
    parser.add_argument("--no-seed", action="store_true", help="Skip seeding default devices/releases")
    args = parser.parse_args(argv)

    config = ServerConfig(
        host=args.host,
        port=args.port,
        db_path=args.db_path,
        artifact_dir=args.artifact_dir,
        work_dir=args.work_dir,
        admin_token=args.admin_token,
        seed_on_empty=not args.no_seed,
    )
    server = OTAServer(config)
    server.logger.info(
        "OTA server listening on http://%s:%s (db=%s)",
        config.host,
        config.port,
        config.db_path,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.logger.info("Shutting down OTA server...")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
