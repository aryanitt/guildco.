"""Dashboard aggregation, baseline/live test reporting, and client simulation helpers."""

from datetime import datetime, timezone
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Any

from client.updater import ClientConfig, OTAClientError, load_local_state, run_update
from server.config import ServerConfig
from server.db import OTADatabase
from server.logic import (
    is_in_rollout,
    parse_version,
    rollout_bucket,
    select_next_release,
    validate_identifier,
)
from server.storage import compute_sha256_file

_TEST_LINE_RE = re.compile(r"^(test_\S+)\s+\(([^)]+)\)\s+\.\.\.\s+(.+)$")
_RAN_LINE_RE = re.compile(r"^Ran\s+(\d+)\s+tests?\s+in\s+([0-9.]+)s$", re.MULTILINE)


class DuplicateDeviceError(Exception):
    """Raised when registering a device ID that already exists."""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _preview_artifact_bytes(path: Path, max_bytes: int = 160) -> str | None:
    """Return a safe printable preview for small text-like firmware files."""
    try:
        raw = path.read_bytes()[:max_bytes]
    except OSError:
        return None
    if not raw:
        return ""
    try:
        decoded = raw.decode("utf-8")
    except UnicodeDecodeError:
        return f"0x{raw[:32].hex()}..." if len(raw) > 32 else f"0x{raw.hex()}"
    printable = "".join(ch if ch.isprintable() and ch not in "\r\n\t" else " " for ch in decoded)
    return printable.strip()


def inspect_device_workdir(work_dir_root: Path, device_id: str) -> dict[str, Any]:
    """Inspect local simulated client workdir state for a device."""
    device_dir = work_dir_root / device_id
    state = load_local_state(device_dir)
    active_path = device_dir / "active.dat"
    staging_dir = device_dir / "staging"

    active_exists = active_path.is_file()
    active_size = active_path.stat().st_size if active_exists else None
    active_sha256 = compute_sha256_file(active_path) if active_exists else None
    active_preview = _preview_artifact_bytes(active_path) if active_exists else None
    staging_files = (
        sorted(p.name for p in staging_dir.iterdir() if p.is_file())
        if staging_dir.is_dir()
        else []
    )

    return {
        "work_dir": str(device_dir),
        "installed_version": state["installed_version"],
        "reported_version": state["reported_version"],
        "active_exists": active_exists,
        "active_size_bytes": active_size,
        "active_sha256": active_sha256,
        "active_preview": active_preview,
        "staging_files": staging_files,
        "pending_report": (
            state["installed_version"] is not None
            and state["reported_version"] != state["installed_version"]
        ),
    }


def parse_baseline_test_results(project_root: Path) -> dict[str, Any] | None:
    """Parse documented test matrix from TEST_RESULTS.md when no live run has executed yet."""
    path = project_root / "TEST_RESULTS.md"
    if not path.is_file():
        return None

    cases: list[dict[str, str]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped.startswith("| `test_"):
            continue
        cells = [cell.strip() for cell in stripped.strip("|").split("|")]
        if len(cells) < 5:
            continue
        name = cells[0].strip("`")
        cases.append(
            {
                "name": name,
                "scenario": cells[1],
                "expected": cells[2],
                "actual": cells[3],
                "status": cells[4],
            }
        )

    if not cases:
        return None

    passed_count = sum(1 for item in cases if item["status"].upper() == "PASS")
    return {
        "source": "baseline_doc",
        "ran_at": None,
        "passed": passed_count == len(cases),
        "total": len(cases),
        "passed_count": passed_count,
        "failed_count": len(cases) - passed_count,
        "duration_seconds": None,
        "cases": cases,
        "raw_output": None,
    }


def run_unittest_suite(project_root: Path) -> dict[str, Any]:
    """Execute the full unit and end-to-end test suite and parse structured results."""
    started = time.monotonic()
    proc = subprocess.run(
        [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v"],
        cwd=str(project_root),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    elapsed = round(time.monotonic() - started, 3)
    combined = "\n".join(part for part in (proc.stdout, proc.stderr) if part).strip()

    cases: list[dict[str, str]] = []
    # Verbose unittest outputs lines like "test_name (module.Class.test_name) ... ok".
    for raw_line in combined.splitlines():
        line = raw_line.strip()
        match = _TEST_LINE_RE.match(line)
        if match:
            test_name, suite_path, status_raw = match.groups()
            status_upper = "PASS" if status_raw.lower() == "ok" else status_raw.upper()
            cases.append(
                {
                    "name": test_name,
                    "scenario": suite_path,
                    "expected": "Unittest assertion pass",
                    "actual": status_raw,
                    "status": status_upper,
                }
            )

    ran_match = _RAN_LINE_RE.search(combined)
    total = int(ran_match.group(1)) if ran_match else len(cases)
    duration = float(ran_match.group(2)) if ran_match else elapsed
    passed_count = sum(1 for item in cases if item["status"] == "PASS")
    failed_count = max(0, total - passed_count)

    return {
        "source": "live_run",
        "ran_at": _utc_now_iso(),
        "passed": proc.returncode == 0,
        "exit_code": proc.returncode,
        "total": total,
        "passed_count": passed_count if cases else (total if proc.returncode == 0 else 0),
        "failed_count": failed_count if cases else (0 if proc.returncode == 0 else total),
        "duration_seconds": duration,
        "cases": cases,
        "raw_output": combined,
    }


def run_client_simulation(
    server_url: str,
    work_dir_root: Path,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Run one real HTTP OTA client update cycle against the local server."""
    device_id = validate_identifier(payload.get("device_id"), "device_id")
    credential = payload.get("credential")
    if not isinstance(credential, str) or not credential.strip():
        raise ValueError("credential must be a non-empty string")

    config = ClientConfig(
        server_url=server_url,
        device_id=device_id,
        credential=credential.strip(),
        work_dir=work_dir_root / device_id,
        timeout=5.0,
        max_retries=1,
        retry_delay=0.05,
        simulate_truncate=bool(payload.get("simulate_truncate", False)),
        simulate_corrupt=bool(payload.get("simulate_corrupt", False)),
        simulate_health_fail=bool(payload.get("simulate_health_fail", False)),
        simulate_interrupt_before_activate=bool(
            payload.get("simulate_interrupt_before_activate", False)
        ),
        simulate_report_fail=bool(payload.get("simulate_report_fail", False)),
    )

    try:
        result = run_update(config)
        response = {
            "ok": result.exit_code == 0,
            "error_type": None,
            "outcome": result.outcome,
            "message": result.message,
            "version": result.version,
            "downloaded": result.downloaded,
            "activated": result.activated,
            "reported": result.reported,
            "exit_code": result.exit_code,
        }
    except OTAClientError as exc:
        response = {
            "ok": False,
            "error_type": type(exc).__name__,
            "outcome": "failed",
            "message": str(exc),
            "version": None,
            "downloaded": False,
            "activated": False,
            "reported": False,
            "exit_code": exc.exit_code,
        }

    response["device_id"] = device_id
    response["local_workdir"] = inspect_device_workdir(work_dir_root, device_id)
    return response


def register_device_from_api(db: OTADatabase, payload: dict[str, Any]) -> dict[str, Any]:
    """Validate and register a new test device without returning its credential."""
    device_id = validate_identifier(payload.get("device_id"), "device_id")
    tenant = validate_identifier(payload.get("tenant"), "tenant")
    model = validate_identifier(payload.get("model"), "model")
    version_raw = payload.get("current_version", "1.0.0")
    parse_version(version_raw)
    current_version = str(version_raw)

    credential = payload.get("credential")
    if not isinstance(credential, str) or len(credential.strip()) < 4:
        raise ValueError("credential must be a string with at least 4 characters")

    if db.get_device_by_id(device_id) is not None:
        raise DuplicateDeviceError(f"device '{device_id}' already exists")

    db.register_device(device_id, tenant, model, current_version, credential.strip())
    created = db.get_device_by_id(device_id)
    assert created is not None
    return {
        "device_id": created["device_id"],
        "tenant": created["tenant"],
        "model": created["model"],
        "current_version": created["current_version"],
        "updated_at": created["updated_at"],
        "rollout_bucket": rollout_bucket(device_id),
    }


def build_dashboard_payload(
    db: OTADatabase,
    config: ServerConfig,
    project_root: Path,
    last_test_run: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build sanitized fleet, release, rollout, workdir, activity, and test state."""
    devices_raw = db.list_devices()
    releases_raw = db.list_all_releases()
    latest_reports = db.latest_device_statuses()
    events = db.list_events(limit=80)

    releases_by_tm: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for rel in releases_raw:
        releases_by_tm.setdefault((rel["tenant"], rel["model"]), []).append(rel)

    devices_out: list[dict[str, Any]] = []
    devices_with_update = 0
    for dev in devices_raw:
        bucket = rollout_bucket(dev["device_id"])
        tm_releases = releases_by_tm.get((dev["tenant"], dev["model"]), [])
        selected = select_next_release(dev, tm_releases)
        current_tuple = parse_version(dev["current_version"])

        blocked_newer: list[dict[str, Any]] = []
        for rel in tm_releases:
            if parse_version(rel["version"]) > current_tuple and not is_in_rollout(
                dev["device_id"], rel["rollout_percentage"]
            ):
                blocked_newer.append(
                    {
                        "version": rel["version"],
                        "rollout_percentage": rel["rollout_percentage"],
                        "reason": f"bucket {bucket} >= rollout {rel['rollout_percentage']}%",
                    }
                )
        blocked_newer.sort(key=lambda item: parse_version(item["version"]), reverse=True)

        next_release = None
        if selected is not None:
            devices_with_update += 1
            next_release = {
                "version": selected["version"],
                "sha256": selected["sha256"],
                "size_bytes": selected["size_bytes"],
                "rollout_percentage": selected["rollout_percentage"],
                "download_url": f"/artifacts/{selected['tenant']}/{selected['model']}/{selected['version']}",
            }

        last_report = latest_reports.get(dev["device_id"])
        devices_out.append(
            {
                "device_id": dev["device_id"],
                "tenant": dev["tenant"],
                "model": dev["model"],
                "current_version": dev["current_version"],
                "updated_at": dev["updated_at"],
                "rollout_bucket": bucket,
                "next_release": next_release,
                "blocked_newer_releases": blocked_newer,
                "last_report": last_report,
                "local_workdir": inspect_device_workdir(config.work_dir, dev["device_id"]),
            }
        )

    releases_sorted = sorted(
        releases_raw,
        key=lambda rel: (rel["tenant"], rel["model"], parse_version(rel["version"])),
        reverse=True,
    )
    releases_out: list[dict[str, Any]] = []
    for rel in releases_sorted:
        matching = [
            dev
            for dev in devices_raw
            if dev["tenant"] == rel["tenant"] and dev["model"] == rel["model"]
        ]
        eligible_count = sum(
            1 for dev in matching if is_in_rollout(dev["device_id"], rel["rollout_percentage"])
        )
        installed_count = sum(1 for dev in matching if dev["current_version"] == rel["version"])
        releases_out.append(
            {
                "tenant": rel["tenant"],
                "model": rel["model"],
                "version": rel["version"],
                "sha256": rel["sha256"],
                "size_bytes": rel["size_bytes"],
                "rollout_percentage": rel["rollout_percentage"],
                "created_at": rel["created_at"],
                "download_url": f"/artifacts/{rel['tenant']}/{rel['model']}/{rel['version']}",
                "matching_devices": len(matching),
                "eligible_devices": eligible_count,
                "installed_devices": installed_count,
            }
        )

    tenants = sorted({dev["tenant"] for dev in devices_raw} | {rel["tenant"] for rel in releases_raw})
    models = sorted({dev["model"] for dev in devices_raw} | {rel["model"] for rel in releases_raw})
    test_results = last_test_run or parse_baseline_test_results(project_root)

    return {
        "generated_at": _utc_now_iso(),
        "server": {
            "status": "ok",
            "host": config.host,
            "port": config.port,
            "db_path": str(config.db_path),
            "artifact_dir": str(config.artifact_dir),
            "work_dir": str(config.work_dir),
        },
        "summary": {
            "devices_total": len(devices_out),
            "devices_with_update": devices_with_update,
            "devices_up_to_date": len(devices_out) - devices_with_update,
            "releases_total": len(releases_out),
            "events_total": len(events),
            "tenants": tenants,
            "models": models,
        },
        "devices": devices_out,
        "releases": releases_out,
        "events": events,
        "test_results": test_results,
    }
