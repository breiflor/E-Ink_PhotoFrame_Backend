"""Optional single-password session cookie authentication."""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from typing import Any

from fastapi import HTTPException, Request, Response, status

from backend.database import Database

SESSION_COOKIE_NAME = "eink_session"
SESSION_TTL_SECONDS = 30 * 24 * 3600  # 30 days


class AuthManager:
    """Manages optional admin-password authentication.

    When admin_password is empty, authentication is disabled so LAN/VPN deployments
    work with zero friction. When set, protects all /api/* routes via an HttpOnly
    HMAC-SHA256 signed cookie.
    """

    def __init__(self, admin_password: str, db: Database) -> None:
        self._password = admin_password.strip()
        self._db = db
        self._secret = self._load_or_create_secret()

    def _load_or_create_secret(self) -> str:
        existing = self._db.get_setting("auth_secret")
        if isinstance(existing, str) and len(existing) >= 32:
            return existing
        secret = secrets.token_hex(32)
        self._db.set_setting("auth_secret", secret)
        return secret

    @property
    def enabled(self) -> bool:
        return bool(self._password)

    def verify_password(self, candidate: str) -> bool:
        if not self.enabled:
            return True
        return hmac.compare_digest(candidate.encode("utf-8"), self._password.encode("utf-8"))

    def _sign(self, payload: str) -> str:
        key = hashlib.sha256((self._secret + ":" + self._password).encode("utf-8")).digest()
        return hmac.new(key, payload.encode("utf-8"), hashlib.sha256).hexdigest()

    def create_token(self) -> str:
        exp = int(time.time()) + SESSION_TTL_SECONDS
        nonce = secrets.token_hex(8)
        payload = f"{exp}.{nonce}"
        sig = self._sign(payload)
        return f"{payload}.{sig}"

    def validate_token(self, token: str | None) -> bool:
        if not self.enabled:
            return True
        if not token:
            return False
        parts = token.split(".")
        if len(parts) != 3:
            return False
        exp_str, nonce, sig = parts
        try:
            exp = int(exp_str)
        except ValueError:
            return False
        if exp < int(time.time()):
            return False
        expected = self._sign(f"{exp_str}.{nonce}")
        return hmac.compare_digest(sig, expected)

    def is_authenticated(self, request: Request) -> bool:
        if not self.enabled:
            return True
        return self.validate_token(request.cookies.get(SESSION_COOKIE_NAME))

    def set_cookie(self, response: Response) -> None:
        token = self.create_token()
        response.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=token,
            max_age=SESSION_TTL_SECONDS,
            httponly=True,
            samesite="lax",
        )

    def clear_cookie(self, response: Response) -> None:
        response.delete_cookie(key=SESSION_COOKIE_NAME, samesite="lax")

    def require(self, request: Request) -> None:
        if not self.is_authenticated(request):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Authentication required",
            )

    def status_payload(self, request: Request) -> dict[str, Any]:
        return {
            "auth_enabled": self.enabled,
            "authenticated": self.is_authenticated(request),
        }
