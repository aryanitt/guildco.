# OTA System Design Note

## 1. End-to-End Request and Update Lifecycle

```text
Admin                     OTA Server (SQLite + Disk)               Device Client (work_dir)
  |                                  |                                        |
  |--- POST /releases -------------->|                                        |
  |    (auth, validate, store bytes, |                                        |
  |     compute SHA-256, save DB)    |                                        |
  |<-- 201 Created ------------------|                                        |
  |                                  |                                        |
  |                                  |   [1] Clean stale staging/ files       |
  |                                  |   [2] Sync any pending local report -->|
  |                                  |<-- POST /device/status (if pending) ---|
  |                                  |                                        |
  |                                  |<-- GET /device/next?device_id=... -----|
  |                                  |    (auth + ownership check, match      |
  |                                  |     stored tenant/model, version >,    |
  |                                  |     deterministic SHA-256 rollout)     |
  |                                  |--- 200 Metadata (or 204 No Content) -->|
  |                                  |                                        |
  |                                  |<-- GET /artifacts/<tenant>/<model>/<v>-|
  |                                  |--- 200 Artifact Bytes ---------------->|
  |                                  |    [3] Write to staging/candidate.tmp  |
  |                                  |    [4] Verify SHA-256 over staged bytes|
  |                                  |    [5] Simulated candidate health check|
  |                                  |    [6] Atomic swap: os.replace -> active|
  |                                  |    [7] Persist local installed_version |
  |                                  |<-- POST /device/status (installed) ----|
  |                                  |--- 200 OK (update reported_version) -->|
```

**Exact client order of operations:**
1. Clean abandoned files in `staging/`.
2. If `state.json` shows an already-activated `installed_version` that has not been acknowledged (`reported_version != installed_version`), retry `POST /device/status` first without re-downloading.
3. Check `GET /device/next` (and guard against already-installed or older versions if returned in metadata).
4. **Download** bytes to `staging/candidate.tmp` (leaving `active.dat` untouched).
5. **Verify** `Content-Length` completeness and SHA-256 over the staged file bytes.
6. **Health check** the staged candidate before touching the active file.
7. **Activate** atomically via `os.replace(staging_path, active_path)` on the same filesystem, then immediately save `installed_version` in `state.json`.
8. **Report** `"installed"` via `POST /device/status`, then record `reported_version` in `state.json`.

## 2. Storage Choices

- **Server (`SQLite` + local filesystem):** `server/db.py` uses SQLite protected by a `threading.RLock` so concurrent requests under `ThreadingHTTPServer` never corrupt state. A `server_meta` marker (`seeded='1'`) ensures default test records are seeded once on a fresh database and preserved across restarts.
- **Artifacts (`server/storage.py`):** Artifacts are written to a `.tmp` file in the target directory, flushed with `os.fsync`, and atomically moved via `os.replace`. Checksums are always computed from the stored bytes on disk. Duplicate `(tenant, model, version)` uploads are rejected with `409 Conflict` before touching disk.
- **Client (`work_dir`):** `staging/candidate.tmp` and `active.dat` reside inside the same `work_dir` filesystem so `os.replace` is atomic on POSIX systems. `state.json` is written using the same shared `atomic_write_bytes` helper.

## 3. Version Comparison and Rollout Rule

- **Version parsing (`server/logic.py`):** Versions must match `^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$` and are converted to `(major, minor, patch)` integer tuples. This ensures `(1, 10, 0) > (1, 9, 0)` and rejects suffixes such as `-beta`.
- **Deterministic rollout (`server/logic.py`):** Rather than Python's built-in `hash()` (which is randomized per process restart), `rollout_bucket(device_id)` computes `int(sha256(device_id).hexdigest()[:8], 16) % 100`. A device is eligible when `bucket < rollout_percentage`, guaranteeing `0%` offers nothing, `100%` offers to all eligible devices, and `25%` remains identical across server restarts.

## 4. Credential Checks and Identity Protection

- Requests pass `Authorization: Bearer <token>`. Admin tokens are verified with `hmac.compare_digest`. Device credentials are hashed with SHA-256 and matched against stored `credential_sha256` hashes in SQLite.
- Missing/unknown credentials return `401`. Authenticated devices attempting `POST /releases`, querying/reporting another `device_id`, or downloading another tenant/model's artifact return `403`.
- Server logs record method, path, device/release ID, status, and errors—never credentials or raw `Authorization` headers.
- Any `tenant` or `model` parameters supplied by a device in query strings or status payloads are ignored; the server uses only the stored device record.

## 5. Client Retry Policy and State Consistency

- HTTP calls use an explicit socket timeout (`timeout=5.0s` default) and bounded retries (`max_retries=2` with linear backoff `retry_delay * attempt`) **only** for transient errors (`URLError`, `TimeoutError`, `IncompleteRead`/socket `OSError`, HTTP `500`/`502`/`503`/`504`).
- Non-retryable failures (`401`, `403`, `400`, `404`, `409`, malformed metadata, checksum mismatch, health check failure) fail immediately without retrying.
- If activation succeeds and `POST /device/status` fails, `state.json` retains `installed_version` locally. Subsequent client runs report `installed_version` first (and refuse to reinstall equal or older versions offered by stale server metadata).

## 6. Recovery and Security Limits

- **Simulated health check vs. production rollback:** This exercise runs a simulated pre-activation check on `candidate.tmp` before `os.replace`. Real embedded/IoT devices require **A/B (dual) partitions**, **bootloader boot-count / watchdog timers**, and **post-boot health verification** so that a kernel panic or broken service *after* switching and rebooting triggers an automatic bootloader rollback to the previous working slot.
- **Local HTTP + test credentials vs. production security:** Binding plain HTTP on `localhost` with shared Bearer test tokens is only suitable for local simulation. A production deployment requires **HTTPS/TLS** (with server/mTLS certificate verification) to prevent eavesdropping and MitM tampering on the network, plus **cryptographically signed release manifests and firmware images** verified against **trusted offline public signing keys** burned into the device—so even a compromised update server cannot push unauthorized firmware.
