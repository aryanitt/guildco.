"""Pure update-selection, version-parsing, and rollout-bucket logic."""

import hashlib
import re
from typing import Any

# Strict 3-part non-negative numeric versions (rejects suffixes like -beta or leading zeros).
_VERSION_RE = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")
# Safe identifier pattern so tenant/model strings cannot cause path traversal in URLs or disk paths.
_IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def parse_version(version: Any) -> tuple[int, int, int]:
    """Parse a three-component numeric version string like '1.10.0' into an integer tuple."""
    if not isinstance(version, str):
        raise ValueError("version must be a string")
    match = _VERSION_RE.match(version)
    if not match:
        raise ValueError(f"invalid version '{version}': expected three numeric parts like '1.9.0'")
    # Convert each part to int so 1.10.0 > 1.9.0 instead of lexicographic string comparison.
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def validate_identifier(value: Any, field_name: str) -> str:
    """Validate that tenant, model, or device IDs are safe non-empty identifiers."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string")
    cleaned = value.strip()
    if cleaned in {".", ".."} or not _IDENTIFIER_RE.match(cleaned):
        raise ValueError(f"{field_name} contains unsupported characters")
    return cleaned


def validate_rollout_percentage(value: Any) -> int:
    """Validate rollout percentage as an integer between 0 and 100 inclusive."""
    # Reject bool explicitly because isinstance(True, int) is True in Python.
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("rollout_percentage must be an integer")
    if value < 0 or value > 100:
        raise ValueError("rollout_percentage must be between 0 and 100")
    return value


def rollout_bucket(device_id: str) -> int:
    """Return a deterministic bucket in 0..99 from device_id across server restarts."""
    # Use SHA-256 instead of built-in hash() because Python randomizes hash() per process.
    digest = hashlib.sha256(device_id.encode("utf-8")).hexdigest()
    return int(digest[:8], 16) % 100


def is_in_rollout(device_id: str, rollout_percentage: int) -> bool:
    """Decide whether a device belongs to the given rollout percentage."""
    if rollout_percentage <= 0:
        return False
    if rollout_percentage >= 100:
        return True
    return rollout_bucket(device_id) < rollout_percentage


def select_next_release(device: dict[str, Any], releases: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Return the highest eligible newer release for the device, or None."""
    current_ver = parse_version(device["current_version"])
    device_id = device["device_id"]
    eligible: list[tuple[tuple[int, int, int], dict[str, Any]]] = []

    for rel in releases:
        # Enforce strict tenant and hardware model match from stored records.
        if rel["tenant"] != device["tenant"] or rel["model"] != device["model"]:
            continue
        rel_ver = parse_version(rel["version"])
        if rel_ver <= current_ver:
            continue
        if not is_in_rollout(device_id, rel["rollout_percentage"]):
            continue
        eligible.append((rel_ver, rel))

    if not eligible:
        return None
    # Offer the newest version among all eligible candidates.
    eligible.sort(key=lambda item: item[0], reverse=True)
    return eligible[0][1]
