"""Secrets handling: encryption at rest, signed URLs and Telegram Mini App auth."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from dataclasses import dataclass
from urllib.parse import parse_qsl

from cryptography.fernet import Fernet, InvalidToken, MultiFernet


def _fernet_from_secret(secret: str, context: str) -> Fernet:
    digest = hashlib.sha256(f"{context}:{secret}".encode()).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


class SecretBox:
    """Encrypts small secrets (workspace API keys).

    ``APP_SECRET`` is the primary key. The legacy key derived from the bot token is
    kept as a decrypt-only fallback so values stored by earlier releases stay
    readable and are transparently re-encrypted (see :meth:`needs_rotation`).
    """

    def __init__(self, bot_token: str, app_secret: str | None) -> None:
        legacy = _fernet_from_secret(bot_token, "auto-posting:user-ai")
        if app_secret:
            primary = _fernet_from_secret(app_secret, "autoposting:secretbox:v2")
            self._fernet = MultiFernet([primary, legacy])
            self._primary = primary
        else:
            self._fernet = MultiFernet([legacy])
            self._primary = legacy

    def encrypt(self, value: str) -> str:
        return self._primary.encrypt(value.encode()).decode("ascii")

    def decrypt(self, token: str) -> str | None:
        try:
            return self._fernet.decrypt(token.encode("ascii")).decode()
        except (InvalidToken, ValueError, UnicodeError):
            return None

    def needs_rotation(self, token: str) -> bool:
        try:
            self._primary.decrypt(token.encode("ascii"))
            return False
        except (InvalidToken, ValueError):
            return self.decrypt(token) is not None


class UrlSigner:
    """Short-lived HMAC signatures for media/avatar links used by the Mini App."""

    def __init__(self, secret: str) -> None:
        self._key = hashlib.sha256(f"autoposting:url-signer:{secret}".encode()).digest()

    def sign(self, *parts: object) -> str:
        payload = ":".join(str(part) for part in parts).encode()
        return hmac.new(self._key, payload, hashlib.sha256).hexdigest()[:40]

    def verify(self, signature: str, *parts: object) -> bool:
        return hmac.compare_digest(signature or "", self.sign(*parts))

    def signed_query(self, ttl_seconds: int, *parts: object) -> str:
        """A link valid for one to two TTLs. It stays the same within a TTL, so browsers can cache what it points to."""
        exp = (int(time.time()) // ttl_seconds + 2) * ttl_seconds
        return f"exp={exp}&sig={self.sign(exp, *parts)}"

    def verify_query(self, exp: int, signature: str, *parts: object) -> bool:
        return exp >= int(time.time()) and self.verify(signature, exp, *parts)


class InitDataError(ValueError):
    pass


@dataclass(frozen=True)
class TelegramWebAppUser:
    id: int
    first_name: str
    username: str
    raw: dict


def validate_init_data(raw: str, bot_token: str, *, max_age_seconds: int = 86400) -> TelegramWebAppUser:
    """Validate ``Telegram.WebApp.initData`` as documented by Telegram."""
    if not raw:
        raise InitDataError("Telegram initData відсутній")
    try:
        pairs = dict(parse_qsl(raw, keep_blank_values=True, strict_parsing=True))
    except ValueError as exc:
        raise InitDataError("Некоректний Telegram initData") from exc
    received = pairs.pop("hash", "")
    if not received:
        raise InitDataError("Telegram signature відсутній")
    check = "\n".join(f"{key}={value}" for key, value in sorted(pairs.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    expected = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, received):
        raise InitDataError("Telegram signature не пройшла перевірку")
    try:
        auth_date = int(pairs.get("auth_date") or 0)
    except ValueError:
        auth_date = 0
    if not auth_date or abs(time.time() - auth_date) > max_age_seconds:
        raise InitDataError("Сесія Mini App застаріла, відкрий її знову")
    try:
        user = json.loads(pairs.get("user") or "{}")
        user_id = int(user.get("id") or 0)
    except (ValueError, TypeError) as exc:
        raise InitDataError("Некоректний користувач Telegram") from exc
    if not user_id:
        raise InitDataError("Некоректний користувач Telegram")
    return TelegramWebAppUser(
        id=user_id,
        first_name=str(user.get("first_name") or ""),
        username=str(user.get("username") or ""),
        raw=user,
    )
