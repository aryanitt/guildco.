"""Shared artifact storage, atomic file writes, and SHA-256 helpers."""

import hashlib
import os
from pathlib import Path


def compute_sha256_bytes(data: bytes) -> str:
    """Compute hex SHA-256 digest over raw bytes."""
    return hashlib.sha256(data).hexdigest()


def compute_sha256_file(file_path: Path) -> str:
    """Compute hex SHA-256 digest by streaming bytes from disk."""
    hasher = hashlib.sha256()
    with file_path.open("rb") as handle:
        while chunk := handle.read(65536):
            hasher.update(chunk)
    return hasher.hexdigest()


def atomic_write_bytes(target_path: Path, data: bytes, tmp_path: Path | None = None) -> None:
    """Write bytes to a temp file in the same filesystem and atomically replace target_path."""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    staging = tmp_path or target_path.with_name(f".{target_path.name}.tmp")
    try:
        with staging.open("wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(staging, target_path)
    finally:
        if staging.exists():
            staging.unlink()


def release_artifact_path(artifact_dir: Path, tenant: str, model: str, version: str) -> Path:
    """Build the canonical filesystem path for a stored release artifact."""
    return artifact_dir / tenant / model / version / "artifact.bin"


def store_artifact_bytes(
    artifact_dir: Path, tenant: str, model: str, version: str, data: bytes
) -> tuple[Path, str, int]:
    """Atomically store artifact bytes on disk and compute SHA-256 from the stored file."""
    if not data:
        raise ValueError("artifact payload cannot be empty")

    target_path = release_artifact_path(artifact_dir, tenant, model, version)
    if target_path.exists():
        # Never overwrite an existing release artifact on disk.
        raise FileExistsError(f"artifact already exists for {tenant}/{model}/{version}")

    atomic_write_bytes(target_path, data)
    # Compute checksum directly from the persisted file bytes as required.
    return target_path, compute_sha256_file(target_path), target_path.stat().st_size
