#!/usr/bin/env python3
"""Drive safe dry-run validations against real ATS postings through the API."""
import argparse
import json
import sys
import time

import httpx


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("urls", nargs="+", help="real Workday/iCIMS/SuccessFactors job URLs")
    parser.add_argument("--api", default="http://127.0.0.1:8000")
    parser.add_argument("--timeout", type=float, default=900)
    args = parser.parse_args()

    failures = 0
    with httpx.Client(base_url=args.api, timeout=30) as client:
        for url in args.urls:
            response = client.post(
                "/applications/requests",
                json={"url": url, "mode": "dry_run"},
            )
            if response.status_code != 200:
                failures += 1
                print(f"FAIL {url}: request returned {response.status_code}: {response.text}")
                continue
            application = response.json()
            application_id = application["id"]
            deadline = time.monotonic() + args.timeout
            while time.monotonic() < deadline:
                state = client.get(f"/applications/{application_id}")
                state.raise_for_status()
                row = state.json()
                if row["status"] in {"DRY_RUN_COMPLETE", "FAILED", "NEEDS_HUMAN"}:
                    break
                time.sleep(3)
            fields = client.get(f"/applications/{application_id}/fields").json()
            shots = client.get(f"/applications/{application_id}/screenshots").json()
            success = row["status"] == "DRY_RUN_COMPLETE"
            failures += not success
            print(
                json.dumps(
                    {
                        "url": url,
                        "status": row["status"],
                        "error": row.get("error"),
                        "fields": len(fields),
                        "screenshots": len(shots),
                    },
                    ensure_ascii=False,
                )
            )
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
