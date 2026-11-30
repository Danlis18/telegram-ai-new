"""Entrypoint: ``python -m app``."""

import asyncio
import sys

from pydantic import ValidationError

from app.core.config import Settings
from app.core.logging import setup_logging


def load_settings() -> Settings:
    """Stop with a readable message. Values are never printed: they include keys and tokens."""
    try:
        return Settings()
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(map(str, e['loc'])).upper()}: {e['msg']}" for e in exc.errors(include_input=False, include_url=False)
        )
        sys.exit(f"Configuration error: {problems}")


def main() -> None:
    setup_logging(load_settings().log_level)
    from app.runtime import run

    try:
        import uvloop  # faster, lower-CPU event loop on Linux
    except ImportError:
        asyncio.run(run())
    else:
        uvloop.run(run())


if __name__ == "__main__":
    main()
