# Local OTA Server, Device Client & Admin Panel

A lightweight Over-The-Air (OTA) firmware release server, simulated HTTP device client, and browser-based **OTA Admin Panel** built purely with the Python 3 standard library (`http.server`, `sqlite3`, `hashlib`, `urllib`, `unittest`) and zero third-party dependencies.

## Highlights

- **Browser Admin Panel (`http://127.0.0.1:8000/`)**: Inspect server health, connected devices, current device firmware versions, deterministic SHA-256 rollout buckets (`0–99`), local client `workdir` state (`state.json` and `active.dat`), published releases, sanitized audit events, and live `unittest` results from one interface.
- **One-Step Device Version Update**: Enter a new 3-part version (`X.Y.Z`), rollout percentage (`0–100`), and firmware text or binary file in the UI to publish a release (`POST /releases`) and trigger the real HTTP client update pipeline (`client.updater.run_update`).
- **Safe Atomic Client Pipeline**: Stages downloads under `workdir/<device_id>/staging/candidate.tmp`, validates `Content-Length` and `SHA-256`, runs pre-activation health checks, performs atomic `os.replace()` into `active.dat`, persists local state before reporting, and retries pending status reports without re-downloading.
- **Strict Tenant, Model & Auth Isolation**: Credentials are stored as SHA-256 digests (`credential_sha256`), never raw tokens; device credentials cannot publish releases or query/download other tenants, models, or devices; server logs never record tokens.

---

## Admin Panel Preview

### 1. Overview & Connected Devices
Monitor server status, connected devices per tenant, each device's current version, deterministic rollout bucket, local `workdir` state, and eligible updates.

![OTA Admin Panel Overview and Connected Devices](docs/screenshots/01-overview-devices.png)

### 2. Update Device to New Version & Published Releases
Publish a new firmware release and immediately apply it to a target device (or pull an already-eligible release), inspect `Latest Update Result`, and browse immutable stored artifacts.

![Update Device to New Version and Latest Result](docs/screenshots/02-update-and-releases.png)

### 3. Sanitized Activity Log & Live Test Verification
Inspect all sanitized OTA HTTP activity (`update_offered`, `artifact_served`, `status_installed`, `release_created`, rejections) and run the entire `unittest` suite directly from the UI.

![OTA Activity Log and Automated Verification Results](docs/screenshots/03-logs-and-tests.png)

---

## Prerequisites

- **Python 3.10+** (verified on Python 3.14.4)
- No third-party runtime dependencies (`requirements.txt` documents the standard library setup).

## Project Layout

```text
artifacts/                      # Sample update artifacts used to seed and test releases
config/client_config.example.json
docs/screenshots/               # Admin Panel UI screenshots for documentation
server/
  config.py                     # Host, port, storage/workdir paths, and test-only admin token config
  logic.py                      # 3-part version parsing, input validation, deterministic rollout
  storage.py                    # Shared atomic file writer and SHA-256 file/byte helpers
  db.py                         # SQLite schema (devices, releases, events), queries, one-time seeding
  dashboard.py                  # Sanitized dashboard aggregation, client simulator, test runner
  app.py                        # Local HTTP server, OTA endpoints, Admin Panel APIs, static UI serving
  publish.py                    # Helper CLI to upload a local artifact file to POST /releases
  static/                       # Vanilla HTML/CSS/JS Admin Panel UI (index.html, styles.css, app.js)
client/
  updater.py                    # Client update flow, retries, verification, atomic swap, state sync
  cli.py                        # CLI entrypoint with config support and failure simulation flags
tests/
  test_unit.py                  # Unit tests (versions, validation, 1000+ ID rollout distribution)
  test_e2e.py                   # Real HTTP integration, failure, and server-restart persistence tests
  test_dashboard.py             # Admin Panel UI, sanitized dashboard, device registration, simulator tests
```

## Setup & Seeded Test Identities

No package installation is required. Run all commands from the project root directory.

On first startup against a new SQLite database, the server seeds 3 test devices and 3 sample releases:

| Entity | Details | Test Credential |
| :--- | :--- | :--- |
| Admin | Release publisher & Admin Panel actions | `admin-test-token` (or `OTA_ADMIN_TOKEN`) |
| `dev-alpha-1` | `tenant-a`, `sensor-v1`, `1.0.0` | `dev-alpha-1-test-token` |
| `dev-alpha-2` | `tenant-a`, `sensor-v2`, `1.0.0` | `dev-alpha-2-test-token` |
| `dev-beta-1` | `tenant-b`, `sensor-v1`, `1.0.0` | `dev-beta-1-test-token` |

Seeded releases loaded from `artifacts/`:
- `tenant-a / sensor-v1 / 1.0.0` (`100%` rollout)
- `tenant-a / sensor-v1 / 1.1.0` (`100%` rollout)
- `tenant-a / sensor-v2 / 1.0.0` (`100%` rollout)

## Running the Server & Admin Panel

Start the server bound to `127.0.0.1:8000`:

```bash
python3 -m server.app --host 127.0.0.1 --port 8000
```

Then open **`http://127.0.0.1:8000/`** in your browser and click **Use Test Token** in the top bar (or paste your `--admin-token`) to unlock release publishing, device registration, client simulation, and live test execution.

Verify health from the terminal:

```bash
curl -i http://127.0.0.1:8000/healthz
```

## Running the Device Client (CLI)

### Using the sample config file

```bash
python3 -m client.cli --config config/client_config.example.json
```

### Using CLI flags directly

```bash
python3 -m client.cli \
  --server http://127.0.0.1:8000 \
  --device-id dev-alpha-1 \
  --credential dev-alpha-1-test-token \
  --work-dir ./workdir/dev-alpha-1
```

On success, the client activates `./workdir/dev-alpha-1/active.dat` and records local state in `./workdir/dev-alpha-1/state.json`.

### Simulating Failures on the Client

Each pre-activation failure flag leaves any existing `active.dat` untouched (and leaves no `active.dat` on a first installation):

```bash
python3 -m client.cli --config config/client_config.example.json --simulate-corrupt
python3 -m client.cli --config config/client_config.example.json --simulate-truncate
python3 -m client.cli --config config/client_config.example.json --simulate-health-fail
python3 -m client.cli --config config/client_config.example.json --simulate-interrupt-before-activate
```

Simulate a status report failure after local activation (`exit_code=2`), then retry syncing on the next run without re-downloading:

```bash
python3 -m client.cli --config config/client_config.example.json --simulate-report-fail
python3 -m client.cli --config config/client_config.example.json
```

## Publishing a Release (CLI or HTTP)

### Option 1: Helper CLI (`server.publish`)

```bash
python3 -m server.publish \
  --server http://127.0.0.1:8000 \
  --admin-token admin-test-token \
  --tenant tenant-a \
  --model sensor-v1 \
  --version 1.2.0 \
  --rollout 100 \
  --file artifacts/tenant-a_sensor-v1_1.1.0.bin
```

### Option 2: Direct HTTP call to `POST /releases`

```bash
curl -i -X POST http://127.0.0.1:8000/releases \
  -H "Authorization: Bearer admin-test-token" \
  -H "Content-Type: application/json" \
  -d '{
    "tenant": "tenant-a",
    "model": "sensor-v1",
    "version": "1.2.0",
    "rollout_percentage": 50,
    "artifact_text": "FIRMWARE_IMAGE v1.2.0"
  }'
```

## HTTP API Reference

All authenticated endpoints expect `Authorization: Bearer <token>`.

### Core OTA Endpoints

1. **`GET /healthz`** (unauthenticated)
   - `200 OK`: `{"status": "ok"}`

2. **`POST /releases`** (admin credential required; device token returns `403`, missing/invalid returns `401`)
   - Request JSON (`artifact_b64` or `artifact_text`):
     ```json
     {
       "tenant": "tenant-a",
       "model": "sensor-v1",
       "version": "1.2.0",
       "rollout_percentage": 100,
       "artifact_b64": "<base64-encoded bytes>"
     }
     ```
   - `201 Created`: returns metadata including `sha256`, `size_bytes`, `rollout_percentage`, `created_at`, and `download_url`.
   - `400 Bad Request` on missing/invalid fields, invalid 3-part numeric version, invalid rollout (`0..100`), or malformed JSON.
   - `409 Conflict` if `(tenant, model, version)` already exists (never overwrites stored bytes).

3. **`GET /device/next?device_id=<id>`** (device credential matching `<id>` required; mismatched ID returns `403`, missing `device_id` returns `400`)
   - `200 OK`: metadata (`device_id`, `tenant`, `model`, `version`, `sha256`, `size_bytes`, `rollout_percentage`, `download_url`) when an eligible newer update exists.
   - `204 No Content` when no newer eligible update exists.

4. **`GET /artifacts/<tenant>/<model>/<version>`** (authenticated device matching `<tenant>/<model>`, or admin)
   - `200 OK`: raw `application/octet-stream` artifact bytes.
   - `403 Forbidden` if a device requests another tenant or model's artifact.
   - `404 Not Found` if release or artifact file does not exist.

5. **`POST /device/status`** (device credential matching `device_id` required)
   - Request JSON (`status` must be `"installed"` or `"failed"`; supplied `tenant`/`model` fields are ignored):
     ```json
     {
       "device_id": "dev-alpha-1",
       "version": "1.1.0",
       "status": "installed"
     }
     ```
   - `200 OK`: returns `device_id`, `tenant`, `model`, `current_version`, and `status`.

### Admin Panel & Dashboard Endpoints

- **`GET /` and `GET /static/<asset>`**: Serves the Admin Panel web UI (`200 OK`, path traversal outside `server/static/` returns `404`).
- **`GET /api/dashboard`**: Read-only sanitized overview JSON (`server`, `summary`, `devices` without `credential_sha256`, `releases`, `events`, `test_results`).
- **`GET /api/admin/check`** (admin token required): Verifies admin authorization (`200 OK`).
- **`POST /api/devices`** (admin token required): Registers a new test device (`201 Created` or `409 Conflict`).
- **`POST /api/simulate-client`** (admin token required): Runs `client.updater.run_update` for a device against the running server and returns the structured outcome + `local_workdir` snapshot.
- **`POST /api/tests/run`** (admin token required): Runs `python3 -m unittest discover -s tests -v` and returns parsed live results.

## Running Tests

Run the entire unit, end-to-end HTTP, and Admin Panel test suite (`21` tests) with one command:

```bash
python3 -m unittest discover -s tests -v
```

All tests use isolated temporary directories and separate temporary SQLite databases. Additional design and debugging notes are available in [DESIGN.md](DESIGN.md), [DEBUG_LOG.md](DEBUG_LOG.md), and [TEST_RESULTS.md](TEST_RESULTS.md).

## Cleanup

Remove local runtime server databases, client test working directories, and Python caches:

```bash
rm -rf server_data workdir __pycache__ */__pycache__
```
