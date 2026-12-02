"""SQLite persistence and initial seed management for the OTA server."""

from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import threading
from typing import Any

from server.storage import compute_sha256_bytes, compute_sha256_file, release_artifact_path, store_artifact_bytes

# Default seeded test devices: 2 in tenant-a (different models) + 1 in tenant-b.
DEFAULT_SEED_DEVICES = (
    ("dev-alpha-1", "tenant-a", "sensor-v1", "1.0.0", "dev-alpha-1-test-token"),
    ("dev-alpha-2", "tenant-a", "sensor-v2", "1.0.0", "dev-alpha-2-test-token"),
    ("dev-beta-1", "tenant-b", "sensor-v1", "1.0.0", "dev-beta-1-test-token"),
)

# Default seeded releases loaded from sample artifacts on first initialization.
DEFAULT_SEED_RELEASES = (
    ("tenant-a", "sensor-v1", "1.0.0", "tenant-a_sensor-v1_1.0.0.bin", 100),
    ("tenant-a", "sensor-v1", "1.1.0", "tenant-a_sensor-v1_1.1.0.bin", 100),
    ("tenant-a", "sensor-v2", "1.0.0", "tenant-a_sensor-v2_1.0.0.bin", 100),
)


class DuplicateReleaseError(Exception):
    """Raised when attempting to create a release that already exists."""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class OTADatabase:
    """Thread-safe SQLite wrapper storing devices, releases, and seed state."""

    def __init__(self, db_path: Path, artifact_dir: Path) -> None:
        self.db_path = db_path
        self.artifact_dir = artifact_dir
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.artifact_dir.mkdir(parents=True, exist_ok=True)
        # Serialize DB operations across request threads cleanly.
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock, self._conn:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS server_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS devices (
                    device_id TEXT PRIMARY KEY,
                    tenant TEXT NOT NULL,
                    model TEXT NOT NULL,
                    current_version TEXT NOT NULL,
                    credential_sha256 TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS releases (
                    tenant TEXT NOT NULL,
                    model TEXT NOT NULL,
                    version TEXT NOT NULL,
                    artifact_location TEXT NOT NULL,
                    sha256 TEXT NOT NULL,
                    size_bytes INTEGER NOT NULL,
                    rollout_percentage INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (tenant, model, version)
                );
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    method TEXT NOT NULL,
                    path TEXT NOT NULL,
                    status INTEGER NOT NULL,
                    result TEXT NOT NULL,
                    device_id TEXT,
                    release_id TEXT,
                    error TEXT
                );
                """
            )

    def close(self) -> None:
        """Close the underlying SQLite connection."""
        with self._lock:
            self._conn.close()

    def seed_if_empty(self, seed_artifacts_dir: Path) -> None:
        """Populate initial test devices and sample releases once on a fresh database."""
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM server_meta WHERE key = 'seeded'"
            ).fetchone()
            if row is not None:
                return

            now = _utc_now_iso()
            with self._conn:
                for device_id, tenant, model, version, token in DEFAULT_SEED_DEVICES:
                    # Store SHA-256 of credential so raw tokens are never persisted in SQLite.
                    cred_hash = compute_sha256_bytes(token.encode("utf-8"))
                    self._conn.execute(
                        """
                        INSERT OR IGNORE INTO devices
                            (device_id, tenant, model, current_version, credential_sha256, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (device_id, tenant, model, version, cred_hash, now),
                    )

                for tenant, model, version, filename, rollout in DEFAULT_SEED_RELEASES:
                    sample_file = seed_artifacts_dir / filename
                    if sample_file.exists():
                        data = sample_file.read_bytes()
                    else:
                        data = f"DUMMY_ARTIFACT {tenant} {model} {version}\n".encode("utf-8")

                    target_path = release_artifact_path(self.artifact_dir, tenant, model, version)
                    if not target_path.exists():
                        stored_path, sha256_hex, size_bytes = store_artifact_bytes(
                            self.artifact_dir, tenant, model, version, data
                        )
                    else:
                        stored_path = target_path
                        sha256_hex = compute_sha256_file(target_path)
                        size_bytes = target_path.stat().st_size

                    rel_loc = str(stored_path.relative_to(self.artifact_dir))
                    self._conn.execute(
                        """
                        INSERT OR IGNORE INTO releases
                            (tenant, model, version, artifact_location, sha256, size_bytes, rollout_percentage, created_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (tenant, model, version, rel_loc, sha256_hex, size_bytes, rollout, now),
                    )

                # Mark seeded so restarts preserve any updates or mutations.
                self._conn.execute(
                    "INSERT OR REPLACE INTO server_meta (key, value) VALUES ('seeded', '1')"
                )
                self._conn.execute(
                    """
                    INSERT INTO events
                        (created_at, method, path, status, result, device_id, release_id, error)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (now, "SYSTEM", "/seed", 200, "seeded_defaults", None, None, None),
                )

    def register_device(
        self, device_id: str, tenant: str, model: str, current_version: str, credential: str
    ) -> None:
        """Insert or replace a device record (used by tests and setup helpers)."""
        cred_hash = compute_sha256_bytes(credential.encode("utf-8"))
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO devices
                    (device_id, tenant, model, current_version, credential_sha256, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (device_id, tenant, model, current_version, cred_hash, _utc_now_iso()),
            )

    def get_device_by_id(self, device_id: str) -> dict[str, Any] | None:
        """Fetch a device record by ID."""
        with self._lock:
            row = self._conn.execute(
                "SELECT device_id, tenant, model, current_version, credential_sha256, updated_at "
                "FROM devices WHERE device_id = ?",
                (device_id,),
            ).fetchone()
            return dict(row) if row else None

    def get_device_by_credential(self, credential: str) -> dict[str, Any] | None:
        """Authenticate a device by hashing the presented credential."""
        cred_hash = compute_sha256_bytes(credential.encode("utf-8"))
        with self._lock:
            row = self._conn.execute(
                "SELECT device_id, tenant, model, current_version, credential_sha256, updated_at "
                "FROM devices WHERE credential_sha256 = ?",
                (cred_hash,),
            ).fetchone()
            return dict(row) if row else None

    def list_releases_for_device(self, tenant: str, model: str) -> list[dict[str, Any]]:
        """Return all stored releases matching a tenant and hardware model."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT tenant, model, version, artifact_location, sha256, size_bytes, rollout_percentage, created_at "
                "FROM releases WHERE tenant = ? AND model = ?",
                (tenant, model),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_release(self, tenant: str, model: str, version: str) -> dict[str, Any] | None:
        """Return a specific release by its composite identity."""
        with self._lock:
            row = self._conn.execute(
                "SELECT tenant, model, version, artifact_location, sha256, size_bytes, rollout_percentage, created_at "
                "FROM releases WHERE tenant = ? AND model = ? AND version = ?",
                (tenant, model, version),
            ).fetchone()
            return dict(row) if row else None

    def create_release(
        self,
        tenant: str,
        model: str,
        version: str,
        rollout_percentage: int,
        artifact_bytes: bytes,
    ) -> dict[str, Any]:
        """Persist artifact bytes and release metadata, rejecting duplicate release identities."""
        with self._lock:
            existing = self.get_release(tenant, model, version)
            if existing is not None:
                raise DuplicateReleaseError(f"release {tenant}/{model}/{version} already exists")

            try:
                stored_path, sha256_hex, size_bytes = store_artifact_bytes(
                    self.artifact_dir, tenant, model, version, artifact_bytes
                )
            except FileExistsError as exc:
                raise DuplicateReleaseError(str(exc)) from exc

            rel_loc = str(stored_path.relative_to(self.artifact_dir))
            created_at = _utc_now_iso()
            try:
                with self._conn:
                    self._conn.execute(
                        """
                        INSERT INTO releases
                            (tenant, model, version, artifact_location, sha256, size_bytes, rollout_percentage, created_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            tenant,
                            model,
                            version,
                            rel_loc,
                            sha256_hex,
                            size_bytes,
                            rollout_percentage,
                            created_at,
                        ),
                    )
            except sqlite3.IntegrityError as exc:
                # Roll back stored artifact if a concurrent insert claimed the primary key.
                if stored_path.exists():
                    stored_path.unlink()
                raise DuplicateReleaseError(f"release {tenant}/{model}/{version} already exists") from exc

            return {
                "tenant": tenant,
                "model": model,
                "version": version,
                "artifact_location": rel_loc,
                "sha256": sha256_hex,
                "size_bytes": size_bytes,
                "rollout_percentage": rollout_percentage,
                "created_at": created_at,
            }

    def update_device_version(self, device_id: str, new_version: str) -> dict[str, Any] | None:
        """Update only a device's current_version, preserving stored tenant and model."""
        with self._lock, self._conn:
            cur = self._conn.execute(
                "UPDATE devices SET current_version = ?, updated_at = ? WHERE device_id = ?",
                (new_version, _utc_now_iso(), device_id),
            )
            if cur.rowcount == 0:
                return None
        return self.get_device_by_id(device_id)

    def list_devices(self) -> list[dict[str, Any]]:
        """Return public metadata for all registered devices without credential hashes."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT device_id, tenant, model, current_version, updated_at "
                "FROM devices ORDER BY tenant ASC, model ASC, device_id ASC"
            ).fetchall()
            return [dict(r) for r in rows]

    def list_all_releases(self) -> list[dict[str, Any]]:
        """Return all stored releases across tenants and models."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT tenant, model, version, artifact_location, sha256, size_bytes, rollout_percentage, created_at "
                "FROM releases ORDER BY created_at DESC"
            ).fetchall()
            return [dict(r) for r in rows]

    def record_event(
        self,
        method: str,
        path: str,
        status: int,
        result: str,
        device_id: str | None = None,
        release_id: str | None = None,
        error: str | None = None,
    ) -> None:
        """Persist a sanitized OTA operational event without any credential material."""
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO events
                    (created_at, method, path, status, result, device_id, release_id, error)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (_utc_now_iso(), method, path, status, result, device_id, release_id, error),
            )

    def list_events(self, limit: int = 100) -> list[dict[str, Any]]:
        """Return recent OTA events ordered newest-first."""
        safe_limit = max(1, min(limit, 500))
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, created_at, method, path, status, result, device_id, release_id, error "
                "FROM events ORDER BY id DESC LIMIT ?",
                (safe_limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def latest_device_statuses(self) -> dict[str, dict[str, Any]]:
        """Return the latest POST /device/status report recorded per device."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT e.device_id, e.result, e.release_id, e.created_at, e.status, e.error
                FROM events e
                INNER JOIN (
                    SELECT device_id, MAX(id) AS max_id
                    FROM events
                    WHERE path = '/device/status' AND device_id IS NOT NULL AND status = 200
                    GROUP BY device_id
                ) latest ON e.id = latest.max_id
                """
            ).fetchall()
            return {row["device_id"]: dict(row) for row in rows}
