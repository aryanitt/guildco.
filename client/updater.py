"""OTA client update pipeline: check, stage, verify, health-check, atomic activate, and report."""

from dataclasses import dataclass
import http.client
import json
import os
from pathlib import Path
import re
import time
from typing import Any, Callable
import urllib.error
import urllib.parse
import urllib.request

from server.logic import parse_version
from server.storage import atomic_write_bytes, compute_sha256_file

_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")
# Transient HTTP status codes safe to retry with bounded backoff.
_TRANSIENT_HTTP_CODES = {500, 502, 503, 504}


class OTAClientError(Exception):
    """Base error for OTA client failures."""

    exit_code: int = 1


class AuthenticationError(OTAClientError):
    """Raised on 401/403 responses; never retried."""


class MetadataError(OTAClientError):
    """Raised when server update metadata is invalid or incomplete."""


class DownloadError(OTAClientError):
    """Raised when downloading the artifact fails or truncates."""


class ChecksumError(OTAClientError):
    """Raised when downloaded bytes do not match expected SHA-256."""


class HealthCheckError(OTAClientError):
    """Raised when the pre-activation candidate health check fails."""


class InterruptedUpdateError(OTAClientError):
    """Raised when update execution is interrupted before activation."""


class ServerRequestError(OTAClientError):
    """Raised when server requests fail after bounded retries or non-retryable 4xx."""


@dataclass(frozen=True)
class ClientConfig:
    """Configuration for a single simulated OTA client run."""

    server_url: str
    device_id: str
    credential: str
    work_dir: Path
    timeout: float = 5.0
    max_retries: int = 2
    retry_delay: float = 0.2
    simulate_truncate: bool = False
    simulate_corrupt: bool = False
    simulate_health_fail: bool = False
    simulate_interrupt_before_activate: bool = False
    simulate_report_fail: bool = False


@dataclass(frozen=True)
class UpdateResult:
    """Structured outcome returned by a client update cycle."""

    outcome: str
    message: str
    version: str | None = None
    downloaded: bool = False
    activated: bool = False
    reported: bool = False
    exit_code: int = 0


def load_local_state(work_dir: Path) -> dict[str, Any]:
    """Read local installed/reported version tracking from state.json."""
    path = work_dir / "state.json"
    if not path.exists():
        return {"installed_version": None, "reported_version": None}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {"installed_version": None, "reported_version": None}
        return {
            "installed_version": data.get("installed_version"),
            "reported_version": data.get("reported_version"),
        }
    except (OSError, json.JSONDecodeError):
        return {"installed_version": None, "reported_version": None}


def save_local_state(work_dir: Path, installed_version: str | None, reported_version: str | None) -> None:
    """Atomically persist local installed/reported version state using shared atomic writer."""
    payload = json.dumps(
        {"installed_version": installed_version, "reported_version": reported_version},
        indent=2,
    ).encode("utf-8")
    atomic_write_bytes(work_dir / "state.json", payload)


def cleanup_staging(staging_dir: Path) -> None:
    """Remove any abandoned staging files without touching active.dat."""
    if not staging_dir.exists():
        return
    for item in staging_dir.iterdir():
        if item.is_file():
            item.unlink()


def _extract_error_message(exc: urllib.error.HTTPError) -> str:
    try:
        raw = exc.read().decode("utf-8", errors="replace")
        parsed = json.loads(raw)
        if isinstance(parsed, dict) and "error" in parsed:
            return str(parsed["error"])
        return raw or str(exc.reason)
    except Exception:
        return str(exc.reason)
    finally:
        # Close HTTPError response handle so Python 3.14 does not emit ResourceWarning.
        exc.close()


def _with_transient_retries(
    max_retries: int,
    retry_delay: float,
    operation: Callable[[], Any],
) -> Any:
    """Retry transient network/5xx errors with bounded backoff; fail fast on 4xx/auth errors."""
    attempt = 0
    while True:
        try:
            return operation()
        except urllib.error.HTTPError as exc:
            detail = _extract_error_message(exc)
            if exc.code in (401, 403):
                raise AuthenticationError(
                    f"Authentication/authorization failed (HTTP {exc.code}): {detail}"
                ) from exc
            if exc.code in _TRANSIENT_HTTP_CODES and attempt < max_retries:
                attempt += 1
                time.sleep(retry_delay * attempt)
                continue
            raise ServerRequestError(f"Server returned HTTP {exc.code}: {detail}") from exc
        except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as exc:
            if attempt < max_retries:
                attempt += 1
                time.sleep(retry_delay * attempt)
                continue
            raise ServerRequestError(f"Network error contacting server: {exc}") from exc


def _http_json_request(
    config: ClientConfig,
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any] | None]:
    url = f"{config.server_url.rstrip('/')}{path}"
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Authorization": f"Bearer {config.credential}"}
    if body is not None:
        headers["Content-Type"] = "application/json"

    def _call() -> tuple[int, dict[str, Any] | None]:
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        with urllib.request.urlopen(req, timeout=config.timeout) as resp:
            status = resp.status
            raw = resp.read()
            if status == 204 or not raw:
                return status, None
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise MetadataError(f"Server returned malformed JSON metadata from {path}") from exc
            if not isinstance(parsed, dict):
                raise MetadataError(f"Server returned non-object metadata from {path}")
            return status, parsed

    return _with_transient_retries(config.max_retries, config.retry_delay, _call)


def _validate_metadata(meta: dict[str, Any]) -> tuple[str, str, str]:
    version = meta.get("version")
    sha256_expected = meta.get("sha256")
    download_url = meta.get("download_url")

    if not isinstance(version, str):
        raise MetadataError("Invalid update metadata: missing string 'version'")
    try:
        parse_version(version)
    except ValueError as exc:
        raise MetadataError(f"Invalid update metadata version: {exc}") from exc

    if not isinstance(sha256_expected, str) or not _SHA256_HEX_RE.match(sha256_expected):
        raise MetadataError("Invalid update metadata: 'sha256' must be a 64-char hex digest")

    if not isinstance(download_url, str) or not download_url.strip():
        raise MetadataError("Invalid update metadata: missing 'download_url'")

    return version, sha256_expected.lower(), download_url.strip()


def _download_to_staging(config: ClientConfig, download_url: str, staging_path: Path) -> None:
    """Download artifact bytes into a staging file on the same filesystem as active.dat."""
    full_url = (
        download_url
        if download_url.startswith(("http://", "https://"))
        else f"{config.server_url.rstrip('/')}/{download_url.lstrip('/')}"
    )

    def _download_once() -> None:
        req = urllib.request.Request(
            full_url,
            method="GET",
            headers={"Authorization": f"Bearer {config.credential}"},
        )
        with urllib.request.urlopen(req, timeout=config.timeout) as resp:
            content_len = resp.headers.get("Content-Length")
            expected_len = int(content_len) if content_len and content_len.isdigit() else None
            total_written = 0
            with staging_path.open("wb") as out:
                while chunk := resp.read(16384):
                    out.write(chunk)
                    total_written += len(chunk)
                out.flush()
                os.fsync(out.fileno())
            if expected_len is not None and total_written != expected_len:
                raise DownloadError(
                    f"Truncated download: expected {expected_len} bytes, received {total_written}"
                )

    try:
        _with_transient_retries(config.max_retries, config.retry_delay, _download_once)
    except ServerRequestError as exc:
        raise DownloadError(str(exc)) from exc


def _run_candidate_health_check(staging_path: Path, simulate_fail: bool) -> None:
    """Simulated pre-activation candidate check (does not implement real post-boot rollback)."""
    if simulate_fail:
        raise HealthCheckError("Simulated candidate health check failed before activation")
    if not staging_path.is_file() or staging_path.stat().st_size <= 0:
        raise HealthCheckError("Candidate staging file is missing or empty")
    with staging_path.open("rb") as handle:
        if not handle.read(64):
            raise HealthCheckError("Candidate staging file could not be read")


def _report_status(config: ClientConfig, version: str, status: str) -> None:
    if config.simulate_report_fail:
        raise ServerRequestError("Simulated status report failure after activation")
    _http_json_request(
        config,
        "POST",
        "/device/status",
        body={"device_id": config.device_id, "version": version, "status": status},
    )


def _apply_simulations(staging_path: Path, config: ClientConfig) -> None:
    """Apply explicit test failure hooks in staging before verification/activation."""
    if config.simulate_truncate:
        raw = staging_path.read_bytes()
        staging_path.write_bytes(raw[: max(1, len(raw) // 2)] if len(raw) > 1 else b"")
    if config.simulate_corrupt:
        raw = bytearray(staging_path.read_bytes())
        if raw:
            raw[0] ^= 0xFF
        staging_path.write_bytes(bytes(raw))


def _check_already_installed_or_older(
    config: ClientConfig,
    work_dir: Path,
    local_installed: str | None,
    candidate_version: str,
) -> UpdateResult | None:
    """Prevent reinstalling an active version or downgrading if server state lags behind."""
    if local_installed is None:
        return None
    local_tuple = parse_version(local_installed)
    offered_tuple = parse_version(candidate_version)
    if offered_tuple == local_tuple:
        try:
            _report_status(config, local_installed, "installed")
            save_local_state(work_dir, local_installed, local_installed)
            reported = True
        except OTAClientError:
            reported = False
        return UpdateResult(
            outcome="skipped_already_installed",
            message=f"Version {candidate_version} is already installed locally; skipped reinstall.",
            version=candidate_version,
            reported=reported,
            exit_code=0 if reported else 2,
        )
    if offered_tuple < local_tuple:
        return UpdateResult(
            outcome="skipped_older_version",
            message=(
                f"Server offered older version {candidate_version} while "
                f"{local_installed} is installed; refused downgrade."
            ),
            version=candidate_version,
            exit_code=0,
        )
    return None


def run_update(config: ClientConfig) -> UpdateResult:
    """Execute one full OTA client check/download/verify/health/activate/report cycle."""
    work_dir = Path(config.work_dir)
    staging_dir = work_dir / "staging"
    active_path = work_dir / "active.dat"
    work_dir.mkdir(parents=True, exist_ok=True)
    staging_dir.mkdir(parents=True, exist_ok=True)

    # Clear any abandoned staging files left behind by an earlier crash before downloading.
    cleanup_staging(staging_dir)

    state = load_local_state(work_dir)
    local_installed = state["installed_version"] if active_path.is_file() else None
    local_reported = state["reported_version"]

    synced_pending_report = False
    if local_installed is not None and local_reported != local_installed:
        # Retry pending status report first so server state catches up without reinstalling.
        try:
            _report_status(config, local_installed, "installed")
            local_reported = local_installed
            save_local_state(work_dir, local_installed, local_reported)
            synced_pending_report = True
        except AuthenticationError:
            raise
        except OTAClientError as exc:
            return UpdateResult(
                outcome="report_pending",
                message=(
                    f"Version {local_installed} is already activated locally, "
                    f"but reporting to server still failed: {exc}"
                ),
                version=local_installed,
                exit_code=2,
            )

    query_id = urllib.parse.quote(config.device_id, safe="")
    status_code, metadata = _http_json_request(config, "GET", f"/device/next?device_id={query_id}")
    if status_code == 204 or metadata is None:
        if synced_pending_report:
            return UpdateResult(
                outcome="report_synced",
                message=f"Synced pending status report for {local_installed}; no newer update available.",
                version=local_installed,
                reported=True,
            )
        return UpdateResult(
            outcome="up_to_date",
            message="No update available (device is up to date).",
            version=local_installed,
            reported=True,
        )

    candidate_version, expected_sha256, download_url = _validate_metadata(metadata)
    skip_result = _check_already_installed_or_older(
        config, work_dir, local_installed, candidate_version
    )
    if skip_result is not None:
        return skip_result

    staging_path = staging_dir / "candidate.tmp"
    activated = False
    try:
        _download_to_staging(config, download_url, staging_path)
        _apply_simulations(staging_path, config)

        # Reuse shared streaming SHA-256 verification helper over staged bytes.
        actual_sha256 = compute_sha256_file(staging_path)
        if actual_sha256 != expected_sha256:
            raise ChecksumError(
                f"Checksum mismatch for {candidate_version}: "
                f"expected {expected_sha256}, got {actual_sha256}"
            )

        _run_candidate_health_check(staging_path, config.simulate_health_fail)
        if config.simulate_interrupt_before_activate:
            raise InterruptedUpdateError(
                "Simulated interruption before atomic activation; active installation unchanged"
            )

        # Atomically swap staging candidate into active.dat on the same filesystem.
        os.replace(staging_path, active_path)
        activated = True
        # Persist installed_version immediately so a failed report does not trigger reinstall.
        save_local_state(work_dir, candidate_version, local_reported)
    finally:
        if not activated:
            cleanup_staging(staging_dir)

    try:
        _report_status(config, candidate_version, "installed")
        save_local_state(work_dir, candidate_version, candidate_version)
        return UpdateResult(
            outcome="updated",
            message=f"Successfully installed and reported version {candidate_version}.",
            version=candidate_version,
            downloaded=True,
            activated=True,
            reported=True,
        )
    except AuthenticationError:
        raise
    except OTAClientError as exc:
        return UpdateResult(
            outcome="activated_report_failed",
            message=(
                f"Activated version {candidate_version} locally, "
                f"but failed to report status to server: {exc}"
            ),
            version=candidate_version,
            downloaded=True,
            activated=True,
            reported=False,
            exit_code=2,
        )
