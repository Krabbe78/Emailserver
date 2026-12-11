"""Start: python -m projekthub  (Host/Port über PROJEKTHUB_HOST / PROJEKTHUB_PORT)."""
import os

import uvicorn


def main() -> None:
    uvicorn.run("projekthub.api:build_from_env", factory=True,
                host=os.environ.get("PROJEKTHUB_HOST", "127.0.0.1"),
                port=int(os.environ.get("PROJEKTHUB_PORT", "8100")),
                proxy_headers=True,
                forwarded_allow_ips=os.environ.get("PROJEKTHUB_TRUSTED_PROXIES", "127.0.0.1"),
                server_header=False)


if __name__ == "__main__":
    main()
