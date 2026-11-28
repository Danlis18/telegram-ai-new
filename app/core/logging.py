import logging
import sys


def setup_logging(level: str = "INFO") -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stdout,
        force=True,
    )
    # Per-request INFO logs from HTTP/Telegram libraries are noise in production
    # and cost CPU/IO on every poll. Warnings and errors still surface.
    for noisy in ("httpx", "httpcore", "telethon", "telegram.ext", "apscheduler", "uvicorn.access", "openai"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
