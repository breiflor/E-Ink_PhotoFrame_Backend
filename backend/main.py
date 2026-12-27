"""Application entrypoint for Uvicorn / Docker."""

from __future__ import annotations

import logging

import uvicorn

from backend.config import AppConfig


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    cfg = AppConfig()
    uvicorn.run(
        "backend.app:create_app",
        factory=True,
        host=cfg.host,
        port=cfg.port,
        log_level="info",
    )


if __name__ == "__main__":
    main()
