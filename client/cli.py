"""Command-line entrypoint for the simulated OTA device client."""

import argparse
import json
from pathlib import Path
import sys
from typing import Any

from client.updater import ClientConfig, OTAClientError, run_update


def _load_config_file(path: Path) -> dict[str, Any]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("config file must contain a JSON object")
    return raw


def build_config(args: argparse.Namespace) -> ClientConfig:
    """Merge optional JSON config file with CLI arguments (CLI flags win)."""
    file_cfg: dict[str, Any] = {}
    if args.config is not None:
        file_cfg = _load_config_file(args.config)

    server = args.server or file_cfg.get("server")
    device_id = args.device_id or file_cfg.get("device_id")
    credential = args.credential or file_cfg.get("credential")
    work_dir_raw = args.work_dir or file_cfg.get("work_dir")

    missing = [
        name
        for name, val in (
            ("server", server),
            ("device_id", device_id),
            ("credential", credential),
            ("work_dir", work_dir_raw),
        )
        if not val
    ]
    if missing:
        raise ValueError(f"missing required client configuration: {', '.join(missing)}")

    return ClientConfig(
        server_url=str(server),
        device_id=str(device_id),
        credential=str(credential),
        work_dir=Path(str(work_dir_raw)),
        timeout=float(args.timeout if args.timeout is not None else file_cfg.get("timeout", 5.0)),
        max_retries=int(
            args.max_retries if args.max_retries is not None else file_cfg.get("max_retries", 2)
        ),
        retry_delay=float(
            args.retry_delay if args.retry_delay is not None else file_cfg.get("retry_delay", 0.2)
        ),
        simulate_truncate=bool(args.simulate_truncate),
        simulate_corrupt=bool(args.simulate_corrupt),
        simulate_health_fail=bool(args.simulate_health_fail),
        simulate_interrupt_before_activate=bool(args.simulate_interrupt_before_activate),
        simulate_report_fail=bool(args.simulate_report_fail),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run one OTA update check and safe activation cycle.")
    parser.add_argument("--config", type=Path, help="Path to JSON client configuration file")
    parser.add_argument("--server", help="OTA server base URL (e.g. http://127.0.0.1:8000)")
    parser.add_argument("--device-id", help="Device identifier")
    parser.add_argument("--credential", help="Device test credential token")
    parser.add_argument("--work-dir", help="Local device working directory containing active.dat")
    parser.add_argument("--timeout", type=float, default=None, help="HTTP timeout in seconds")
    parser.add_argument("--max-retries", type=int, default=None, help="Retries for transient failures")
    parser.add_argument("--retry-delay", type=float, default=None, help="Base retry backoff in seconds")
    parser.add_argument(
        "--simulate-truncate",
        action="store_true",
        help="Simulate a truncated download before checksum verification",
    )
    parser.add_argument(
        "--simulate-corrupt",
        action="store_true",
        help="Simulate corrupted bytes in staging before checksum verification",
    )
    parser.add_argument(
        "--simulate-health-fail",
        action="store_true",
        help="Simulate a failed candidate health check before activation",
    )
    parser.add_argument(
        "--simulate-interrupt-before-activate",
        action="store_true",
        help="Simulate interruption immediately before atomic activation",
    )
    parser.add_argument(
        "--simulate-report-fail",
        action="store_true",
        help="Simulate status report failure after successful activation",
    )
    args = parser.parse_args(argv)

    try:
        config = build_config(args)
        result = run_update(config)
    except ValueError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 1
    except OTAClientError as exc:
        print(f"Update failed: {exc}", file=sys.stderr)
        return exc.exit_code

    stream = sys.stdout if result.exit_code == 0 else sys.stderr
    print(f"[{result.outcome}] {result.message}", file=stream)
    return result.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
