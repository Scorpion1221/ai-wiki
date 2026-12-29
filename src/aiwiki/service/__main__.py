"""Run the service: `AIWIKI_BUNDLE=... AIWIKI_TOKEN=... python -m aiwiki.service`."""
from __future__ import annotations

import os

# Exceed cloudflared's default 90 s origin idle connection pool timeout so the proxy closes idle
# sockets cleanly first instead of colliding with uvicorn's 5 s default (e.g. workspace._poll POLL_S=5).
DEFAULT_KEEP_ALIVE_S = 120
MAX_KEEP_ALIVE_S = 86400


def _keep_alive_s() -> int:
    raw = (os.environ.get("AIWIKI_KEEP_ALIVE_S") or "").strip()
    if not raw:
        return DEFAULT_KEEP_ALIVE_S
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(
            f"AIWIKI_KEEP_ALIVE_S must be an integer between 1 and {MAX_KEEP_ALIVE_S}, got {raw!r}"
        ) from exc
    if value < 1 or value > MAX_KEEP_ALIVE_S:
        raise ValueError(
            f"AIWIKI_KEEP_ALIVE_S must be an integer between 1 and {MAX_KEEP_ALIVE_S}, got {raw!r}"
        )
    return value


def main() -> None:
    import uvicorn

    host = os.environ.get("AIWIKI_HOST", "127.0.0.1")
    port = int(os.environ.get("AIWIKI_PORT", "8787"))
    keep_alive = _keep_alive_s()
    uvicorn.run(
        "aiwiki.service.app:app",
        host=host,
        port=port,
        log_level="warning",
        timeout_keep_alive=keep_alive,
    )


if __name__ == "__main__":
    main()
