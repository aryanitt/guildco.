"""Configuration helpers for the local OTA server."""

from dataclasses import dataclass
import os
from pathlib import Path

# Default local repository root so seeded artifacts resolve reliably from any cwd.
PROJECT_ROOT = Path(__file__).resolve().parent.parent


@dataclass(frozen=True)
class ServerConfig:
    """Runtime settings for the HTTP server and persistent storage."""

    host: str = "127.0.0.1"
    port: int = 8000
    db_path: Path = PROJECT_ROOT / "server_data" / "ota.db"
    artifact_dir: Path = PROJECT_ROOT / "server_data" / "artifacts"
    seed_artifacts_dir: Path = PROJECT_ROOT / "artifacts"
    work_dir: Path = PROJECT_ROOT / "workdir"
    # Test-only admin credential; override via OTA_ADMIN_TOKEN or --admin-token.
    admin_token: str = os.environ.get("OTA_ADMIN_TOKEN", "admin-test-token")
    seed_on_empty: bool = True
