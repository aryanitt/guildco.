# Test Results Evidence

**Test Run Command:** `python3 -m unittest discover -s tests -v`
**Result:** Ran 17 tests in 5.180s — **17/17 PASSED (OK, 0 warnings)**
**Live CLI Smoke Command:** Spawned `server.app`, `client.cli --config`, `server.publish`, and all `--simulate-*` failure hooks against a real local HTTP server on `127.0.0.1:8123` — **PASSED**

## Automated Test Matrix

| Test Case | Input / Scenario | Expected Result | Actual Observed Result | Status |
| :--- | :--- | :--- | :--- | :--- |
| `test_numeric_version_ordering_1_10_vs_1_9` | Compare `"1.10.0"` vs `"1.9.0"`, `"0.0.1"` | `(1, 10, 0) > (1, 9, 0)` | Exact match (`ok`) | PASS |
| `test_invalid_versions_rejected` | `"1.9"`, `"1.9.0.1"`, `"1.9.0-beta"`, `"v1.9.0"`, `"-1.0.0"`, `"01.0.0"`, `""`, `123`, `None` | Raises `ValueError` for every case | Raised `ValueError` for all cases (`ok`) | PASS |
| `test_rollout_percentage_validation` | `0`, `25`, `100` vs `-1`, `101`, `True`, `False`, `"25"`, `25.5`, `None` | Accepts `0..100` ints; rejects invalid/bool | Accepted `0,25,100`; raised `ValueError` for invalid (`ok`) | PASS |
| `test_identifier_validation_blocks_path_traversal` | `"tenant-a"` vs `""`, `".."`, `"../etc"`, `"a/b"`, `"a\\b"` | Accepts clean ID; rejects traversal/empty | Passed all subtests (`ok`) | PASS |
| `test_selects_highest_newer_version_matching_tenant_and_model` | Device `1.9.0` with releases `1.8.0`, `1.9.0`, `1.9.5`, `1.10.0`, other tenant/model `2.0.0`/`3.0.0` | Selects `"1.10.0"` matching tenant/model | Returned `"1.10.0"` (`ok`) | PASS |
| `test_equal_older_wrong_model_and_wrong_tenant_return_none` | Equal `1.9.0`, older `1.8.9`, wrong model `sensor-v2`, wrong tenant `tenant-b` | Returns `None` for all four | Returned `None` (`ok`) | PASS |
| `test_rollout_0_25_and_100_percent_distribution_and_determinism` | `1,176` IDs (`676` alphabetic + `500` `dev-XXXX`) at `0%`, `25%`, `100%` | `0%` -> `0`, `100%` -> `1176`, `25%` -> `0.20..0.30` and deterministic repeat | Exact match (`ok`) | PASS |
| `test_healthz_seeded_isolation_and_response_body` | `GET /healthz`, `GET /device/next` for `dev-alpha-1`, `dev-alpha-2`, `dev-beta-1` | `/healthz` 200 `{"status":"ok"}`; `dev-alpha-1` 200 `1.1.0` + SHA-256; others 204 | Verified JSON bodies, SHA-256, and 204s (`ok`) | PASS |
| `test_access_controls_identity_protection_and_no_credential_logs` | Missing/bad tokens, cross-device checks, device `POST /releases`, cross-model artifact, spoofed `?tenant=&model=`, missing artifact | `401`, `403`, `404`, identity preserved, zero credentials in captured logs | All codes matched; tokens absent from logs (`ok`) | PASS |
| `test_release_creation_duplicates_validation_and_malformed_recovery` | Valid `POST /releases` (`1.10.0`), duplicate `1.10.0`, invalid bodies, malformed `"{broken-json"`, follow-up `/healthz`, `publish_release` CLI | `201`, `409` preserving original bytes, `400` without crashing server, `200` after malformed input | All checks passed (`ok`) | PASS |
| `test_restart_preserves_devices_releases_status_and_rollout_buckets` | Subprocess server 1 -> publish `25%` `1.2.0` + update `dev-alpha-1` -> restart into process 2 & process 3 with `200` extra devices | Persists devices/releases/updated version; identical `25%` rollout across restarts | All 200 rollout checks matched across processes (`ok`) | PASS |
| `test_first_install_then_upgrade_and_up_to_date` | Fresh `work_dir` (no `active.dat`) -> `1.1.0` -> `204` -> publish `1.2.0` -> CLI upgrade | Creates `active.dat` with `1.1.0` bytes, `up_to_date`, then atomically upgrades to `1.2.0` bytes | Verified exact `active.dat` bytes and clean staging (`ok`) | PASS |
| `test_failures_leave_existing_and_first_install_intact` | Corrupt, truncate, health-fail, interrupt before activation on both first-install and existing `active.dat` with stale staging file | Raises expected error; no `active.dat` on first install; old bytes intact on existing; staging empty | All 8 subtests passed (`ok`) | PASS |
| `test_unreachable_server_and_bad_auth` | Dead localhost port (`timeout=0.3s`), invalid token | Fails with `ServerRequestError` / `AuthenticationError`; `active.dat` intact | Verified both exceptions and preserved bytes (`ok`) | PASS |
| `test_report_failure_persists_local_state_and_avoids_reinstall` | `simulate_report_fail=True` on `1.1.0`, then normal second run | Run 1 activates `1.1.0` (`exit_code=2`), Run 2 syncs report (`report_synced`) with zero `/artifacts/` download | Verified bytes, `state.json`, zero `artifact_served` log, follow-up `204` (`ok`) | PASS |
| `test_already_installed_or_older_offered_version_not_reinstalled` | Local `state.json` at `1.1.0` when offered `1.1.0`; local at `1.5.0` when server reset to `1.0.0` offering `1.1.0` | `skipped_already_installed` then `skipped_older_version`; sentinel bytes intact | Exact outcomes and sentinel bytes preserved (`ok`) | PASS |
| `test_real_http_truncated_download_and_invalid_metadata` | Rogue HTTP server advertising `Content-Length: 50` and closing after `10` bytes; then malformed version `"1.2"` metadata | Raises `DownloadError` then `MetadataError`; existing `active.dat` intact | Verified both exceptions and preserved bytes (`ok`) | PASS |
