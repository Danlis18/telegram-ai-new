"""Entrypoint: ``python -m app``."""

import asyncio

from app.core.config import Settings
from app.core.logging import setup_logging


def main() -> None:
    setup_logging(Settings().log_level)
    from app.runtime import run

    try:
        import uvloop  # faster, lower-CPU event loop on Linux
    except ImportError:
        asyncio.run(run())
    else:
        uvloop.run(run())


if __name__ == "__main__":
    main()
