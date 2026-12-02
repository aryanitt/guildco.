"""End-to-end HTTP integration tests for OTA server, client, failures, and restart persistence."""

import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import logging
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any
import unittest
import urllib.error
import urllib.request

from client.cli import main as client_cli_main
from client.updater import (
    AuthenticationError,
    ChecksumError,
    ClientConfig,
    DownloadError,
    HealthCheckError,
    InterruptedUpdateError,
    MetadataError,
    ServerRequestError,
    load_local_state,
    run_update,
    save_local_state,
)
from server.app import OTAServer
from server.config import PROJECT_ROOT, ServerConfig
from server.logic import is_in_rollout
from server.publish import publish_release
from server.storage import compute_sha256_bytes


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _http_call(
    base_url: str,
    method: str,
    path: str,
    token: str | None = None,
    json_body: dict[str, Any] | None = None,
    raw_body: bytes | None = None,
) -> tuple[int, bytes]:
    data = json.dumps(json_body).encode("utf-8") if json_body is not None else raw_body
    headers: dict[str, str] = {}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    if json_body is not None or raw_body is not None:
        headers["Content-Type"] = "application/json"

    req = urllib.request.Request(f"{base_url}{path}", data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, exc.read()
        finally:
            exc.close()


class _ServerHarness:
    """Manage an isolated OTAServer in a background thread with captured logs."""

    def __init__(self, tmp_dir: Path, seed_on_empty: bool = True) -> None:
        self.tmp_dir = tmp_dir
        self.log_stream = io.StringIO()
        self.logger = logging.getLogger(f"ota.test.{id(self)}")
        self.logger.handlers.clear()
        self.logger.propagate = False
        handler = logging.StreamHandler(self.log_stream)
        handler.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
        self.logger.addHandler(handler)
        self.logger.setLevel(logging.INFO)

        self.config = ServerConfig(
            host="127.0.0.1",
            port=0,
            db_path=tmp_dir / "server" / "ota.db",
            artifact_dir=tmp_dir / "server" / "artifacts",
            seed_artifacts_dir=PROJECT_ROOT / "artifacts",
            admin_token="test-admin-secret",
            seed_on_empty=seed_on_empty,
        )
        self.server = OTAServer(self.config, logger=self.logger)
        self.port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3.0)


class ServerIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.harness = _ServerHarness(self.tmp_path)

    def tearDown(self) -> None:
        self.harness.stop()
        self.tmp.cleanup()

    def test_healthz_seeded_isolation_and_response_body(self) -> None:
        status, body = _http_call(self.harness.base_url, "GET", "/healthz")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body.decode("utf-8")), {"status": "ok"})

        # Seeded dev-alpha-1 (tenant-a, sensor-v1, 1.0.0) should be offered 1.1.0.
        status, body = _http_call(
            self.harness.base_url,
            "GET",
            "/device/next?device_id=dev-alpha-1",
            token="dev-alpha-1-test-token",
        )
        self.assertEqual(status, 200)
        meta = json.loads(body.decode("utf-8"))
        self.assertEqual(meta["version"], "1.1.0")
        self.assertEqual(meta["tenant"], "tenant-a")
        self.assertEqual(meta["model"], "sensor-v1")
        expected_bytes = (PROJECT_ROOT / "artifacts" / "tenant-a_sensor-v1_1.1.0.bin").read_bytes()
        self.assertEqual(meta["sha256"], compute_sha256_bytes(expected_bytes))

        # Seeded dev-alpha-2 (same tenant, different model sensor-v2) has no update > 1.0.0.
        status, body = _http_call(
            self.harness.base_url,
            "GET",
            "/device/next?device_id=dev-alpha-2",
            token="dev-alpha-2-test-token",
        )
        self.assertEqual(status, 204)
        self.assertEqual(body, b"")

        # Seeded dev-beta-1 (different tenant-b, model sensor-v1) must NOT see tenant-a releases.
        status, _ = _http_call(
            self.harness.base_url,
            "GET",
            "/device/next?device_id=dev-beta-1",
            token="dev-beta-1-test-token",
        )
        self.assertEqual(status, 204)

    def test_access_controls_identity_protection_and_no_credential_logs(self) -> None:
        base = self.harness.base_url
        # Missing credentials -> 401
        status, _ = _http_call(base, "GET", "/device/next?device_id=dev-alpha-1")
        self.assertEqual(status, 401)
        status, _ = _http_call(base, "POST", "/releases", json_body={"tenant": "tenant-a"})
        self.assertEqual(status, 401)

        # Invalid credentials -> 401
        status, _ = _http_call(base, "GET", "/device/next?device_id=dev-alpha-1", token="wrong-token")
        self.assertEqual(status, 401)

        # Authenticated device requesting another device -> 403
        status, _ = _http_call(
            base,
            "GET",
            "/device/next?device_id=dev-alpha-2",
            token="dev-alpha-1-test-token",
        )
        self.assertEqual(status, 403)
        status, _ = _http_call(
            base,
            "POST",
            "/device/status",
            token="dev-alpha-1-test-token",
            json_body={"device_id": "dev-alpha-2", "version": "1.1.0", "status": "installed"},
        )
        self.assertEqual(status, 403)

        # Device attempting to publish a release -> 403
        status, _ = _http_call(
            base,
            "POST",
            "/releases",
            token="dev-alpha-1-test-token",
            json_body={
                "tenant": "tenant-a",
                "model": "sensor-v1",
                "version": "1.2.0",
                "rollout_percentage": 100,
                "artifact_text": "rogue-update",
            },
        )
        self.assertEqual(status, 403)

        # Device attempting to download another model's artifact -> 403
        status, _ = _http_call(
            base,
            "GET",
            "/artifacts/tenant-a/sensor-v2/1.0.0",
            token="dev-alpha-1-test-token",
        )
        self.assertEqual(status, 403)

        # Device-supplied tenant/model query parameters must NOT override stored identity.
        status, body = _http_call(
            base,
            "GET",
            "/device/next?device_id=dev-alpha-1&tenant=tenant-b&model=sensor-v2",
            token="dev-alpha-1-test-token",
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body.decode("utf-8"))["model"], "sensor-v1")

        # Confirm missing artifact returns 404.
        status, _ = _http_call(
            base,
            "GET",
            "/artifacts/tenant-a/sensor-v1/9.9.9",
            token="dev-alpha-1-test-token",
        )
        self.assertEqual(status, 404)

        # Verify no credentials ever appear in server logs.
        logs = self.harness.log_stream.getvalue()
        self.assertNotIn("dev-alpha-1-test-token", logs)
        self.assertNotIn("test-admin-secret", logs)
        self.assertNotIn("wrong-token", logs)

    def test_release_creation_duplicates_validation_and_malformed_recovery(self) -> None:
        base = self.harness.base_url
        admin = "test-admin-secret"
        payload_bytes = b"NEW-FIRMWARE-1.10.0-CONTENT"
        status, body = _http_call(
            base,
            "POST",
            "/releases",
            token=admin,
            json_body={
                "tenant": "tenant-a",
                "model": "sensor-v1",
                "version": "1.10.0",
                "rollout_percentage": 100,
                "artifact_b64": base64.b64encode(payload_bytes).decode("ascii"),
            },
        )
        self.assertEqual(status, 201)
        created = json.loads(body.decode("utf-8"))
        self.assertEqual(created["sha256"], compute_sha256_bytes(payload_bytes))

        # Duplicate release with different bytes -> 409 Conflict; original bytes preserved.
        status, _ = _http_call(
            base,
            "POST",
            "/releases",
            token=admin,
            json_body={
                "tenant": "tenant-a",
                "model": "sensor-v1",
                "version": "1.10.0",
                "rollout_percentage": 50,
                "artifact_text": "OVERWRITE-ATTEMPT",
            },
        )
        self.assertEqual(status, 409)
        dl_status, dl_bytes = _http_call(
            base,
            "GET",
            "/artifacts/tenant-a/sensor-v1/1.10.0",
            token="dev-alpha-1-test-token",
        )
        self.assertEqual(dl_status, 200)
        self.assertEqual(dl_bytes, payload_bytes)

        # Invalid payloads -> 400
        invalid_payloads = [
            {"tenant": "tenant-a", "model": "sensor-v1", "version": "1.10", "rollout_percentage": 100, "artifact_text": "x"},
            {"tenant": "tenant-a", "model": "sensor-v1", "version": "1.10.0-beta", "rollout_percentage": 100, "artifact_text": "x"},
            {"tenant": "tenant-a", "model": "sensor-v1", "version": "1.11.0", "rollout_percentage": 101, "artifact_text": "x"},
            {"tenant": "tenant-a", "model": "sensor-v1", "version": "1.11.0", "rollout_percentage": -1, "artifact_text": "x"},
            {"tenant": "tenant-a", "model": "sensor-v1", "version": "1.11.0", "rollout_percentage": True, "artifact_text": "x"},
            {"tenant": "tenant-a", "model": "sensor-v1", "version": "1.11.0", "rollout_percentage": 100, "artifact_text": ""},
        ]
        for bad in invalid_payloads:
            with self.subTest(bad=bad):
                bad_status, _ = _http_call(base, "POST", "/releases", token=admin, json_body=bad)
                self.assertEqual(bad_status, 400)

        # Malformed JSON must return 400 without killing the server.
        malformed_status, _ = _http_call(
            base,
            "POST",
            "/releases",
            token=admin,
            raw_body=b"{broken-json",
        )
        self.assertEqual(malformed_status, 400)

        # Prove server still handles valid requests immediately afterwards.
        ok_status, ok_body = _http_call(base, "GET", "/healthz")
        self.assertEqual(ok_status, 200)
        self.assertEqual(json.loads(ok_body.decode("utf-8")), {"status": "ok"})

        # Also verify publish_release CLI helper works end-to-end.
        sample_file = self.tmp_path / "cli_artifact.bin"
        sample_file.write_bytes(b"CLI-PUBLISHED-1.11.0")
        cli_created = publish_release(
            server_url=base,
            admin_token=admin,
            tenant="tenant-a",
            model="sensor-v1",
            version="1.11.0",
            rollout_percentage=100,
            artifact_file=sample_file,
        )
        self.assertEqual(cli_created["version"], "1.11.0")
        self.assertEqual(cli_created["sha256"], compute_sha256_bytes(b"CLI-PUBLISHED-1.11.0"))


class ClientWorkflowIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.harness = _ServerHarness(self.tmp_path)

    def tearDown(self) -> None:
        self.harness.stop()
        self.tmp.cleanup()

    def _client_config(self, work_dir: Path, **overrides: Any) -> ClientConfig:
        params: dict[str, Any] = {
            "server_url": self.harness.base_url,
            "device_id": "dev-alpha-1",
            "credential": "dev-alpha-1-test-token",
            "work_dir": work_dir,
            "timeout": 2.0,
            "max_retries": 1,
            "retry_delay": 0.05,
        }
        params.update(overrides)
        return ClientConfig(**params)

    def test_first_install_then_upgrade_and_up_to_date(self) -> None:
        work_dir = self.tmp_path / "client_work"
        active_path = work_dir / "active.dat"
        self.assertFalse(active_path.exists())

        # First installation (no existing active.dat) installs seeded 1.1.0.
        res1 = run_update(self._client_config(work_dir))
        self.assertEqual(res1.outcome, "updated")
        self.assertEqual(res1.version, "1.1.0")
        expected_1_1 = (PROJECT_ROOT / "artifacts" / "tenant-a_sensor-v1_1.1.0.bin").read_bytes()
        self.assertEqual(active_path.read_bytes(), expected_1_1)
        self.assertEqual(list((work_dir / "staging").iterdir()), [])

        # Next run sees 204 No Content and does not touch active.dat.
        res2 = run_update(self._client_config(work_dir))
        self.assertEqual(res2.outcome, "up_to_date")
        self.assertEqual(active_path.read_bytes(), expected_1_1)

        # Publish 1.2.0 with completely distinct bytes and verify upgrade replaces active.dat.
        new_bytes = b"UPGRADE-1.2.0-BYTES-DIFFERENT-FROM-1.1.0"
        status, _ = _http_call(
            self.harness.base_url,
            "POST",
            "/releases",
            token="test-admin-secret",
            json_body={
                "tenant": "tenant-a",
                "model": "sensor-v1",
                "version": "1.2.0",
                "rollout_percentage": 100,
                "artifact_b64": base64.b64encode(new_bytes).decode("ascii"),
            },
        )
        self.assertEqual(status, 201)

        # Invoke via CLI entrypoint to exercise CLI argument parsing too.
        exit_code = client_cli_main(
            [
                "--server",
                self.harness.base_url,
                "--device-id",
                "dev-alpha-1",
                "--credential",
                "dev-alpha-1-test-token",
                "--work-dir",
                str(work_dir),
            ]
        )
        self.assertEqual(exit_code, 0)
        self.assertEqual(active_path.read_bytes(), new_bytes)

    def test_failures_leave_existing_and_first_install_intact(self) -> None:
        failure_cases = [
            ("simulate_corrupt", ChecksumError),
            ("simulate_truncate", ChecksumError),
            ("simulate_health_fail", HealthCheckError),
            ("simulate_interrupt_before_activate", InterruptedUpdateError),
        ]

        # Case A: First install (no active.dat initially) -> failed attempt must leave NO active.dat.
        for flag, exc_cls in failure_cases:
            with self.subTest(mode="first_install", flag=flag):
                work_dir = self.tmp_path / f"first_{flag}"
                cfg = self._client_config(work_dir, **{flag: True})
                with self.assertRaises(exc_cls):
                    run_update(cfg)
                self.assertFalse((work_dir / "active.dat").exists())
                self.assertEqual(list((work_dir / "staging").iterdir()), [])

        # Case B: Existing installation -> failed attempt must preserve exact previous bytes.
        old_bytes = b"OLD-WORKING-ACTIVE-1.0.0"
        for flag, exc_cls in failure_cases:
            with self.subTest(mode="existing_install", flag=flag):
                work_dir = self.tmp_path / f"existing_{flag}"
                work_dir.mkdir(parents=True)
                (work_dir / "active.dat").write_bytes(old_bytes)
                save_local_state(work_dir, "1.0.0", "1.0.0")
                # Drop a stale staging file to confirm the client cleans abandoned staging files.
                (work_dir / "staging").mkdir()
                (work_dir / "staging" / "abandoned.tmp").write_bytes(b"stale")

                cfg = self._client_config(work_dir, **{flag: True})
                with self.assertRaises(exc_cls):
                    run_update(cfg)
                self.assertEqual((work_dir / "active.dat").read_bytes(), old_bytes)
                self.assertEqual(list((work_dir / "staging").iterdir()), [])

    def test_unreachable_server_and_bad_auth(self) -> None:
        work_dir = self.tmp_path / "net_work"
        work_dir.mkdir(parents=True)
        (work_dir / "active.dat").write_bytes(b"KEEP-ME")

        dead_port = _free_port()
        with self.assertRaises(ServerRequestError):
            run_update(
                self._client_config(
                    work_dir,
                    server_url=f"http://127.0.0.1:{dead_port}",
                    timeout=0.3,
                    max_retries=1,
                    retry_delay=0.02,
                )
            )
        self.assertEqual((work_dir / "active.dat").read_bytes(), b"KEEP-ME")

        with self.assertRaises(AuthenticationError):
            run_update(self._client_config(work_dir, credential="bad-cred"))
        self.assertEqual((work_dir / "active.dat").read_bytes(), b"KEEP-ME")

    def test_report_failure_persists_local_state_and_avoids_reinstall(self) -> None:
        work_dir = self.tmp_path / "report_fail_work"
        work_dir.mkdir(parents=True)
        (work_dir / "active.dat").write_bytes(b"OLD-1.0.0")
        save_local_state(work_dir, "1.0.0", "1.0.0")

        # Activate 1.1.0, then fail the status report.
        res1 = run_update(self._client_config(work_dir, simulate_report_fail=True))
        self.assertEqual(res1.outcome, "activated_report_failed")
        self.assertTrue(res1.activated)
        self.assertFalse(res1.reported)
        self.assertEqual(res1.exit_code, 2)

        expected_1_1 = (PROJECT_ROOT / "artifacts" / "tenant-a_sensor-v1_1.1.0.bin").read_bytes()
        self.assertEqual((work_dir / "active.dat").read_bytes(), expected_1_1)
        state = load_local_state(work_dir)
        self.assertEqual(state["installed_version"], "1.1.0")
        self.assertEqual(state["reported_version"], "1.0.0")

        # Next run succeeds in reporting without re-downloading or re-installing 1.1.0.
        logs_before = self.harness.log_stream.getvalue()
        res2 = run_update(self._client_config(work_dir))
        logs_after = self.harness.log_stream.getvalue()[len(logs_before) :]
        self.assertEqual(res2.outcome, "report_synced")
        self.assertFalse(res2.downloaded)
        self.assertFalse(res2.activated)
        self.assertTrue(res2.reported)
        self.assertNotIn("artifact_served", logs_after)
        self.assertEqual(load_local_state(work_dir)["reported_version"], "1.1.0")

        # Server DB now reflects 1.1.0; next /device/next check returns 204.
        status, _ = _http_call(
            self.harness.base_url,
            "GET",
            "/device/next?device_id=dev-alpha-1",
            token="dev-alpha-1-test-token",
        )
        self.assertEqual(status, 204)

    def test_already_installed_or_older_offered_version_not_reinstalled(self) -> None:
        # Scenario 1: Server still offers 1.1.0 even though client already activated 1.1.0 locally.
        work_dir = self.tmp_path / "already_installed_work"
        work_dir.mkdir(parents=True)
        sentinel = b"LOCAL-ACTIVE-1.1.0-KEEP-EXACT-BYTES"
        (work_dir / "active.dat").write_bytes(sentinel)
        save_local_state(work_dir, "1.1.0", "1.1.0")

        res = run_update(self._client_config(work_dir))
        self.assertEqual(res.outcome, "skipped_already_installed")
        self.assertFalse(res.downloaded)
        self.assertFalse(res.activated)
        self.assertEqual((work_dir / "active.dat").read_bytes(), sentinel)

        # Scenario 2: Server still thinks device is on 1.0.0 and offers 1.1.0 while device holds 1.5.0.
        self.harness.server.db.update_device_version("dev-alpha-1", "1.0.0")
        save_local_state(work_dir, "1.5.0", "1.5.0")
        res_older = run_update(self._client_config(work_dir))
        self.assertEqual(res_older.outcome, "skipped_older_version")
        self.assertFalse(res_older.downloaded)
        self.assertFalse(res_older.activated)
        self.assertEqual((work_dir / "active.dat").read_bytes(), sentinel)


class MockedEdgeCasesTests(unittest.TestCase):
    """Test real HTTP truncated streams and malformed metadata using a controlled mock HTTP server."""

    def test_real_http_truncated_download_and_invalid_metadata(self) -> None:
        mode = {"kind": "truncated"}

        class RogueHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def do_GET(self) -> None:
                if self.path.startswith("/device/next"):
                    if mode["kind"] == "bad_meta":
                        body = b'{"version": "1.2", "sha256": "abc"}'
                    else:
                        payload = b"COMPLETE-FIRMWARE-BYTES-SHOULD-BE-LONGER-THAN-THIS"
                        body = json.dumps(
                            {
                                "version": "1.2.0",
                                "sha256": compute_sha256_bytes(payload),
                                "download_url": "/artifacts/trunc",
                            }
                        ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return

                if self.path == "/artifacts/trunc":
                    # Advertise 50 bytes but drop connection after sending only 10 bytes.
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Length", "50")
                    self.end_headers()
                    self.wfile.write(b"ONLY-10-BY")
                    self.wfile.flush()
                    self.connection.close()

        server = ThreadingHTTPServer(("127.0.0.1", 0), RogueHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as td:
                work_dir = Path(td)
                (work_dir / "active.dat").write_bytes(b"INTACT-1.0.0")
                cfg = ClientConfig(
                    server_url=f"http://127.0.0.1:{server.server_address[1]}",
                    device_id="dev-1",
                    credential="tok",
                    work_dir=work_dir,
                    timeout=1.0,
                    max_retries=1,
                    retry_delay=0.02,
                )

                with self.assertRaises(DownloadError):
                    run_update(cfg)
                self.assertEqual((work_dir / "active.dat").read_bytes(), b"INTACT-1.0.0")
                self.assertEqual(list((work_dir / "staging").iterdir()), [])

                mode["kind"] = "bad_meta"
                with self.assertRaises(MetadataError):
                    run_update(cfg)
                self.assertEqual((work_dir / "active.dat").read_bytes(), b"INTACT-1.0.0")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2.0)


class ServerRestartPersistenceTests(unittest.TestCase):
    """Verify persistence and identical rollout membership across real server process restarts."""

    def _start_server_process(self, port: int, db_path: Path, artifact_dir: Path) -> subprocess.Popen[str]:
        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "server.app",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--db-path",
                str(db_path),
                "--artifact-dir",
                str(artifact_dir),
                "--admin-token",
                "restart-admin-token",
            ],
            cwd=str(PROJECT_ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        base_url = f"http://127.0.0.1:{port}"
        deadline = time.time() + 5.0
        while time.time() < deadline:
            try:
                status, _ = _http_call(base_url, "GET", "/healthz")
                if status == 200:
                    return proc
            except Exception:
                time.sleep(0.05)
        proc.kill()
        raise RuntimeError("Server subprocess failed to become healthy")

    def _stop_server_process(self, proc: subprocess.Popen[str]) -> None:
        proc.terminate()
        try:
            proc.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=2.0)
        if proc.stdout:
            proc.stdout.close()
        if proc.stderr:
            proc.stderr.close()

    def test_restart_preserves_devices_releases_status_and_rollout_buckets(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db_path = root / "ota.db"
            artifact_dir = root / "artifacts"
            work_dir = root / "dev_alpha_work"

            # Boot process 1 on a fresh SQLite DB.
            port1 = _free_port()
            proc1 = self._start_server_process(port1, db_path, artifact_dir)
            base1 = f"http://127.0.0.1:{port1}"
            try:
                # Publish a new 1.2.0 release at 25% rollout.
                status, _ = _http_call(
                    base1,
                    "POST",
                    "/releases",
                    token="restart-admin-token",
                    json_body={
                        "tenant": "tenant-a",
                        "model": "sensor-v1",
                        "version": "1.2.0",
                        "rollout_percentage": 25,
                        "artifact_text": "ROLLOUT-25-VERSION-1.2.0",
                    },
                )
                self.assertEqual(status, 201)

                # Update dev-alpha-1 to 1.1.0 (100% seeded release) and report installed status.
                res = run_update(
                    ClientConfig(
                        server_url=base1,
                        device_id="dev-alpha-1",
                        credential="dev-alpha-1-test-token",
                        work_dir=work_dir,
                    )
                )
                self.assertEqual(res.outcome, "updated")
                self.assertEqual(res.version, "1.1.0")
            finally:
                self._stop_server_process(proc1)

            # Seed 200 extra devices (including alphabetic IDs) into the persisted DB while offline.
            from server.db import OTADatabase

            db = OTADatabase(db_path, artifact_dir)
            extra_devices = [f"alphaid-{chr(97 + (i % 26))}{i}" for i in range(200)]
            for did in extra_devices:
                db.register_device(did, "tenant-a", "sensor-v1", "1.0.0", f"tok-{did}")
            db.close()

            # Boot process 2 on the exact same DB and artifact directory.
            port2 = _free_port()
            proc2 = self._start_server_process(port2, db_path, artifact_dir)
            base2 = f"http://127.0.0.1:{port2}"
            try:
                # Confirm dev-alpha-1 keeps its reported 1.1.0 version (does NOT get offered 1.1.0 again).
                s_alpha, body_alpha = _http_call(
                    base2,
                    "GET",
                    "/device/next?device_id=dev-alpha-1",
                    token="dev-alpha-1-test-token",
                )
                if s_alpha == 200:
                    self.assertEqual(json.loads(body_alpha.decode("utf-8"))["version"], "1.2.0")
                else:
                    self.assertEqual(s_alpha, 204)

                # Check rollout membership for all 200 extra devices in process 2.
                membership_run2: dict[str, bool] = {}
                for did in extra_devices:
                    s_dev, b_dev = _http_call(
                        base2,
                        "GET",
                        f"/device/next?device_id={did}",
                        token=f"tok-{did}",
                    )
                    self.assertEqual(s_dev, 200)
                    ver = json.loads(b_dev.decode("utf-8"))["version"]
                    membership_run2[did] = ver == "1.2.0"
                    self.assertEqual(membership_run2[did], is_in_rollout(did, 25))
            finally:
                self._stop_server_process(proc2)

            # Boot process 3 and verify exact same rollout membership after another restart.
            port3 = _free_port()
            proc3 = self._start_server_process(port3, db_path, artifact_dir)
            base3 = f"http://127.0.0.1:{port3}"
            try:
                for did in extra_devices:
                    s_dev, b_dev = _http_call(
                        base3,
                        "GET",
                        f"/device/next?device_id={did}",
                        token=f"tok-{did}",
                    )
                    self.assertEqual(s_dev, 200)
                    ver = json.loads(b_dev.decode("utf-8"))["version"]
                    self.assertEqual(ver == "1.2.0", membership_run2[did])
            finally:
                self._stop_server_process(proc3)


if __name__ == "__main__":
    unittest.main()
