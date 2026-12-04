"""Start: python -m mailhub  (Host/Port über MAILHUB_HOST / MAILHUB_PORT)."""
import os

import uvicorn


def main() -> None:
    uvicorn.run("mailhub.api:build_from_env", factory=True,
                host=os.environ.get("MAILHUB_HOST", "127.0.0.1"),
                port=int(os.environ.get("MAILHUB_PORT", "8000")),
                proxy_headers=True, forwarded_allow_ips=os.environ.get("MAILHUB_TRUSTED_PROXIES", "127.0.0.1"))


if __name__ == "__main__":
    main()
