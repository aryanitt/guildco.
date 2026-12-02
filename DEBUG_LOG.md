# Debugging Log

## Issues Encountered During Implementation and Testing

### Issue 1: Scenario 2 of `test_already_installed_or_older_offered_version_not_reinstalled` returned `up_to_date` instead of `skipped_older_version`

- **Symptom:** Running `python3 -m unittest discover -s tests -v` failed with:
  `AssertionError: 'up_to_date' != 'skipped_older_version'` on `test_already_installed_or_older_offered_version_not_reinstalled`.
- **Initial Hypothesis:** Either `parse_version` comparison in `_check_already_installed_or_older` was inverted, or the server was no longer returning an update to trigger the downgrade guard.
- **Experiment:** Inspected Scenario 1 immediately above Scenario 2 in `tests/test_e2e.py`. In Scenario 1, the client saw `offered == local_installed` (`1.1.0 == 1.1.0`) and correctly called `POST /device/status` to sync the server.
- **Root Cause:** Because Scenario 1 reported `1.1.0` to the shared in-test server database, the server updated `dev-alpha-1` from `1.0.0` to `1.1.0`. When Scenario 2 then set local state to `1.5.0`, the server saw `1.1.0` was already installed and returned `204 No Content`, so the client never reached the older-version metadata check.
- **Fix:** Reset `self.harness.server.db.update_device_version("dev-alpha-1", "1.0.0")` right before Scenario 2 so the server genuinely offered `1.1.0` while the client held `1.5.0`.
- **Regression Check:** Re-ran `python3 -m unittest discover -s tests -v`; `test_already_installed_or_older_offered_version_not_reinstalled` and all 17 tests passed.

### Issue 2: Python 3.14 emitted `ResourceWarning` for unclosed `urllib.error.HTTPError` objects

- **Symptom:** While running `python3 -m unittest discover -s tests -v`, tests exercising `400`, `401`, `403`, `404`, and `409` responses printed:
  `ResourceWarning: Implicitly cleaning up <HTTPError ...>`.
- **Initial Hypothesis:** A test helper or client error handler read the body of a caught `urllib.error.HTTPError` without closing its underlying file/socket wrapper.
- **Experiment:** Checked every `except urllib.error.HTTPError as exc:` block across `client/updater.py`, `server/publish.py`, and `tests/test_e2e.py`.
- **Root Cause:** In Python 3.14, `HTTPError` wraps the open HTTP response socket; calling `exc.read()` inside an `except` block leaves the response object open until garbage collection unless `exc.close()` is called.
- **Fix:** Added `finally: exc.close()` inside `_extract_error_message` (`client/updater.py`), `publish.py`, and `_http_call` (`tests/test_e2e.py`).
- **Regression Check:** Re-ran `python3 -m unittest discover -s tests -v`; all 17 tests passed with zero `ResourceWarning` messages.

---

## Deliberately Injected Failure Experiments

*(Documented separately as requested since only two genuine implementation bugs occurred during development.)*

1. **Corrupted artifact (`--simulate-corrupt` / `simulate_corrupt=True`):**
   - Injected a bitwise flip (`^= 0xFF`) in `staging/candidate.tmp` before SHA-256 verification.
   - Observed: client raised `ChecksumError` with expected vs. actual SHA-256 mismatch, deleted `candidate.tmp`, exited with code `1`, and preserved existing `active.dat` (or left no `active.dat` on first install).
2. **Truncated download (`--simulate-truncate` and rogue HTTP `Content-Length: 50` closing at `10` bytes):**
   - Injected both staging truncation and a real TCP connection drop mid-response.
   - Observed: rogue HTTP server triggered `DownloadError` after bounded retry; CLI `--simulate-truncate` triggered `ChecksumError`; both cleaned `staging/` and left `active.dat` intact.
3. **Failed candidate health check (`--simulate-health-fail`):**
   - Injected pre-activation health check failure after SHA-256 verification passed.
   - Observed: client raised `HealthCheckError`, exited with code `1`, cleaned `staging/`, and never called `os.replace()`.
4. **Interruption before activation (`--simulate-interrupt-before-activate`) & abandoned staging file:**
   - Injected abort right before `os.replace()`, and separately pre-created `staging/abandoned.tmp` before a run.
   - Observed: active installation remained untouched, and stale files in `staging/` were cleaned cleanly.
5. **Status report failure after activation (`--simulate-report-fail`):**
   - Injected `POST /device/status` failure immediately after atomic activation of `1.2.0` in live CLI smoke test (and `1.1.0` in `test_e2e.py`).
   - Observed: client exited with code `2`, kept `active.dat` at the new bytes, saved `installed_version` locally in `state.json`, and on the next run synced `POST /device/status` without re-downloading the artifact (`0` `artifact_served` server log entries).
6. **Malformed server JSON input (`"{broken-json"`) and unreachable server:**
   - Sent malformed JSON to `POST /releases` and pointed client at a closed localhost port.
   - Observed: server returned `400 Bad Request` and immediately served `200 OK` on `/healthz`; client failed cleanly after bounded retries without hanging or corrupting `active.dat`.

---

## Known Limitations and Next Steps

- **Simulated health check vs. real rollback:** Health verification runs only on the staged file prior to `os.replace()`. Real hardware rollback requires dual A/B partitions and a bootloader watchdog to revert if a new image fails after reboot.
- **Transport & artifact signing:** Uses local HTTP and static Bearer test tokens; production requires TLS/HTTPS plus offline-signed release manifests verified on device.
- **Single-process HTTP server:** Uses Python `ThreadingHTTPServer` and SQLite on `localhost`, which is intended for local simulation rather than multi-node horizontal scale or resumable/delta artifact streaming.
- **Next steps if extending beyond this assignment:** Add Ed25519 manifest signature verification on the client, support `Range` requests for resumable downloads, and add a device registration endpoint for dynamic test provisioning.
