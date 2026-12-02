"""Tests for the OTA frontend assets, dashboard aggregation, device registration, and simulator API."""

import json
import logging
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request

from server.app import OTAServer
from server.config import PROJECT_ROOT, ServerConfig
from server.dashboard import parse_baseline_test_results


def _http_call(
    base_url: str,
    method: str,
    path: str,
    token: str | None = None,
    json_body: dict | None = None,
) -> tuple[int, bytes, str]:
    data = json.dumps(json_body).encode("utf-8") if json_body is not None else None
    headers: dict[str, str] = {}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    if json_body is not None:
        headers["Content-Type"] = "application/json"

    req = urllib.request.Request(f"{base_url}{path}", data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            return resp.status, resp.read(), resp.headers.get("Content-Type", "")
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, exc.read(), exc.headers.get("Content-Type", "")
        finally:
            exc.close()


class DashboardAndFrontendTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        logger = logging.getLogger(f"ota.dashboard.test.{id(self)}")
        logger.handlers.clear()
        logger.propagate = False
        logger.addHandler(logging.NullHandler())

        self.config = ServerConfig(
            host="127.0.0.1",
            port=0,
            db_path=self.tmp_path / "server" / "ota.db",
            artifact_dir=self.tmp_path / "server" / "artifacts",
            seed_artifacts_dir=PROJECT_ROOT / "artifacts",
            work_dir=self.tmp_path / "workdir",
            admin_token="dash-admin-token",
            seed_on_empty=True,
        )
        self.server = OTAServer(self.config, logger=logger)
        self.base_url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3.0)
        self.tmp.cleanup()

    def test_frontend_static_assets_and_traversal_block(self) -> None:
        status, body, ctype = _http_call(self.base_url, "GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", ctype)
        self.assertIn(b"OTA Admin Panel", body)

        fav_status, fav_body, _ = _http_call(self.base_url, "GET", "/favicon.ico")
        self.assertEqual(fav_status, 204)
        self.assertEqual(fav_body, b"")

        for asset, expected_mime in (
            ("/static/styles.css", "text/css"),
            ("/static/app.js", "application/javascript"),
        ):
            s_asset, b_asset, c_asset = _http_call(self.base_url, "GET", asset)
            self.assertEqual(s_asset, 200)
            self.assertIn(expected_mime, c_asset)
            self.assertGreater(len(b_asset), 100)

        # Path traversal outside server/static must return 404.
        s_bad, _, _ = _http_call(self.base_url, "GET", "/static/../app.py")
        self.assertEqual(s_bad, 404)

        # Favicon and static requests must not pollute the OTA audit events log.
        _, dash_body, _ = _http_call(self.base_url, "GET", "/api/dashboard")
        events = json.loads(dash_body.decode("utf-8"))["events"]
        self.assertFalse(any(ev["path"] == "/favicon.ico" for ev in events))

    def test_dashboard_payload_is_sanitized_and_includes_results(self) -> None:
        status, body, _ = _http_call(self.base_url, "GET", "/api/dashboard")
        self.assertEqual(status, 200)
        raw_text = body.decode("utf-8")
        self.assertNotIn("credential_sha256", raw_text)
        self.assertNotIn("dash-admin-token", raw_text)
        self.assertNotIn("dev-alpha-1-test-token", raw_text)

        data = json.loads(raw_text)
        self.assertEqual(data["summary"]["devices_total"], 3)
        self.assertEqual(data["summary"]["releases_total"], 3)
        self.assertEqual(data["summary"]["devices_with_update"], 1)

        devices_by_id = {d["device_id"]: d for d in data["devices"]}
        self.assertEqual(devices_by_id["dev-alpha-1"]["next_release"]["version"], "1.1.0")
        self.assertIsNone(devices_by_id["dev-alpha-2"]["next_release"])
        self.assertIsNone(devices_by_id["dev-beta-1"]["next_release"])

        baseline = parse_baseline_test_results(PROJECT_ROOT)
        self.assertIsNotNone(baseline)
        self.assertEqual(data["test_results"]["total"], baseline["total"])

    def test_admin_auth_device_registration_and_client_simulation(self) -> None:
        # Admin check requires admin token (device token -> 403, missing -> 401).
        self.assertEqual(_http_call(self.base_url, "GET", "/api/admin/check")[0], 401)
        self.assertEqual(
            _http_call(self.base_url, "GET", "/api/admin/check", token="dev-alpha-1-test-token")[0],
            403,
        )
        self.assertEqual(
            _http_call(self.base_url, "GET", "/api/admin/check", token="dash-admin-token")[0],
            200,
        )

        # Register a new device via API.
        s_reg, b_reg, _ = _http_call(
            self.base_url,
            "POST",
            "/api/devices",
            token="dash-admin-token",
            json_body={
                "device_id": "dev-alpha-3",
                "tenant": "tenant-a",
                "model": "sensor-v1",
                "current_version": "1.0.0",
                "credential": "dev-alpha-3-secret",
            },
        )
        self.assertEqual(s_reg, 201)
        reg_json = json.loads(b_reg.decode("utf-8"))
        self.assertEqual(reg_json["device_id"], "dev-alpha-3")
        self.assertNotIn("dev-alpha-3-secret", b_reg.decode("utf-8"))

        # Duplicate registration returns 409 Conflict.
        s_dup, _, _ = _http_call(
            self.base_url,
            "POST",
            "/api/devices",
            token="dash-admin-token",
            json_body={
                "device_id": "dev-alpha-3",
                "tenant": "tenant-a",
                "model": "sensor-v1",
                "current_version": "1.0.0",
                "credential": "another-secret",
            },
        )
        self.assertEqual(s_dup, 409)

        # Simulate corrupted update first -> fails checksum, leaves no active.dat.
        s_corrupt, b_corrupt, _ = _http_call(
            self.base_url,
            "POST",
            "/api/simulate-client",
            token="dash-admin-token",
            json_body={
                "device_id": "dev-alpha-3",
                "credential": "dev-alpha-3-secret",
                "simulate_corrupt": True,
            },
        )
        self.assertEqual(s_corrupt, 200)
        corrupt_res = json.loads(b_corrupt.decode("utf-8"))
        self.assertFalse(corrupt_res["ok"])
        self.assertEqual(corrupt_res["error_type"], "ChecksumError")
        self.assertFalse(corrupt_res["local_workdir"]["active_exists"])

        # Simulate normal update -> installs 1.1.0, reports to server, populates workdir.
        s_ok, b_ok, _ = _http_call(
            self.base_url,
            "POST",
            "/api/simulate-client",
            token="dash-admin-token",
            json_body={
                "device_id": "dev-alpha-3",
                "credential": "dev-alpha-3-secret",
            },
        )
        self.assertEqual(s_ok, 200)
        ok_res = json.loads(b_ok.decode("utf-8"))
        self.assertTrue(ok_res["ok"])
        self.assertEqual(ok_res["outcome"], "updated")
        self.assertEqual(ok_res["version"], "1.1.0")
        self.assertTrue(ok_res["local_workdir"]["active_exists"])
        self.assertEqual(ok_res["local_workdir"]["installed_version"], "1.1.0")
        self.assertEqual(ok_res["local_workdir"]["reported_version"], "1.1.0")

        # Dashboard reflects updated version, last report, and sanitized events.
        _, b_dash, _ = _http_call(self.base_url, "GET", "/api/dashboard")
        dash = json.loads(b_dash.decode("utf-8"))
        dev3 = next(d for d in dash["devices"] if d["device_id"] == "dev-alpha-3")
        self.assertEqual(dev3["current_version"], "1.1.0")
        self.assertIsNone(dev3["next_release"])
        self.assertEqual(dev3["last_report"]["result"], "status_installed")
        self.assertTrue(any(e["device_id"] == "dev-alpha-3" for e in dash["events"]))

    def test_live_test_runner_endpoint_parses_unittest_output(self) -> None:
        fake_proc = subprocess.CompletedProcess(
            args=["python3", "-m", "unittest"],
            returncode=0,
            stdout="",
            stderr=(
                "test_sample_one (tests.test_unit.SampleTests.test_sample_one) ... ok\n"
                "test_sample_two (tests.test_unit.SampleTests.test_sample_two) ... ok\n"
                "----------------------------------------------------------------------\n"
                "Ran 2 tests in 0.012s\n\nOK\n"
            ),
        )
        with patch("server.dashboard.subprocess.run", return_value=fake_proc):
            status, body, _ = _http_call(
                self.base_url,
                "POST",
                "/api/tests/run",
                token="dash-admin-token",
            )
        self.assertEqual(status, 200)
        parsed = json.loads(body.decode("utf-8"))
        self.assertEqual(parsed["source"], "live_run")
        self.assertTrue(parsed["passed"])
        self.assertEqual(parsed["total"], 2)
        self.assertEqual(parsed["passed_count"], 2)
        self.assertEqual(len(parsed["cases"]), 2)

        # Dashboard should now expose the cached live test run.
        _, b_dash, _ = _http_call(self.base_url, "GET", "/api/dashboard")
        dash = json.loads(b_dash.decode("utf-8"))
        self.assertEqual(dash["test_results"]["source"], "live_run")
        self.assertEqual(dash["test_results"]["total"], 2)


if __name__ == "__main__":
    unittest.main()
