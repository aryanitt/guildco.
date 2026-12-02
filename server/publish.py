"""Helper CLI to upload a local dummy artifact file to POST /releases."""

import argparse
import base64
import json
import os
from pathlib import Path
import sys
import urllib.error
import urllib.request


def publish_release(
    server_url: str,
    admin_token: str,
    tenant: str,
    model: str,
    version: str,
    rollout_percentage: int,
    artifact_file: Path,
) -> dict:
    """Read artifact bytes from disk and publish them via POST /releases."""
    data = artifact_file.read_bytes()
    payload = json.dumps(
        {
            "tenant": tenant,
            "model": model,
            "version": version,
            "rollout_percentage": rollout_percentage,
            "artifact_b64": base64.b64encode(data).decode("ascii"),
        }
    ).encode("utf-8")

    url = f"{server_url.rstrip('/')}/releases"
    req = urllib.request.Request(
        url,
        data=payload,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {admin_token}",
        },
    )
    with urllib.request.urlopen(req, timeout=10.0) as resp:
        return json.loads(resp.read().decode("utf-8"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Publish a dummy release artifact to the OTA server.")
    parser.add_argument("--server", default="http://127.0.0.1:8000")
    parser.add_argument("--admin-token", default=os.environ.get("OTA_ADMIN_TOKEN", "admin-test-token"))
    parser.add_argument("--tenant", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--version", required=True)
    parser.add_argument("--rollout", type=int, required=True)
    parser.add_argument("--file", type=Path, required=True)
    args = parser.parse_args(argv)

    try:
        result = publish_release(
            server_url=args.server,
            admin_token=args.admin_token,
            tenant=args.tenant,
            model=args.model,
            version=args.version,
            rollout_percentage=args.rollout,
            artifact_file=args.file,
        )
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read().decode("utf-8", errors="replace")
        finally:
            exc.close()
        print(f"Publish failed (HTTP {exc.code}): {body}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"Publish failed: {exc}", file=sys.stderr)
        return 1

    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
