"""Container health check: ask the running bridge whether it is doing its job."""

import json
import sys
import urllib.error
import urllib.request


URL = "http://127.0.0.1:8090/health/live"


def main(url: str = URL) -> int:
    try:
        with urllib.request.urlopen(url, timeout=4) as response:
            payload = json.load(response)
    except urllib.error.HTTPError as exc:
        print(f"unhealthy: {exc.code} {exc.read(500).decode(errors='replace')}")
        return 1
    except (OSError, ValueError) as exc:
        print(f"unhealthy: {exc}")
        return 1
    print("healthy" if payload.get("ok") else f"unhealthy: {payload}")
    return 0 if payload.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
