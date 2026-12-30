"""Passwords, signed session cookies and the request-level user dependency."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from typing import Optional

from fastapi import Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import settings
from .db import get_db
from .models import Tenant, User
from .tenancy import system_scope, tenant_scope

PBKDF2_ROUNDS = 210_000
SESSION_COOKIE = "fatoora_session"
SESSION_TTL = 60 * 60 * 12


def hash_password(password: str, *, salt: bytes | None = None) -> str:
    salt = salt or os.urandom(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, PBKDF2_ROUNDS)
    return f"pbkdf2_sha256${PBKDF2_ROUNDS}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, rounds, salt_hex, digest_hex = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        digest = hashlib.pbkdf2_hmac(
            "sha256", password.encode(), bytes.fromhex(salt_hex), int(rounds)
        )
        return hmac.compare_digest(digest.hex(), digest_hex)
    except Exception:
        return False


def _sign(payload: bytes) -> str:
    return hmac.new(settings.secret_key.encode(), payload, hashlib.sha256).hexdigest()


def create_session_token(user: User) -> str:
    payload = json.dumps(
        {"uid": user.id, "tid": user.tenant_id, "exp": int(time.time()) + SESSION_TTL}
    ).encode()
    body = base64.urlsafe_b64encode(payload).decode().rstrip("=")
    return f"{body}.{_sign(payload)}"


def read_session_token(token: str) -> dict | None:
    try:
        body, sig = token.rsplit(".", 1)
        padded = body + "=" * (-len(body) % 4)
        payload = base64.urlsafe_b64decode(padded)
        if not hmac.compare_digest(sig, _sign(payload)):
            return None
        data = json.loads(payload)
        if data.get("exp", 0) < time.time():
            return None
        return data
    except Exception:
        return None


class CurrentUser:
    def __init__(self, user: User, tenant: Tenant, lang: str):
        self.user = user
        self.tenant = tenant
        self.lang = lang

    @property
    def tenant_id(self) -> int:
        return self.tenant.id

    @property
    def role(self) -> str:
        return self.user.role

    @property
    def actor(self) -> dict:
        return {"email": self.user.email, "role": self.user.role, "name": self.user.name_ar}


def find_user_by_email(session: Session, email: str) -> Optional[User]:
    with system_scope():
        return session.execute(
            select(User).where(User.email == email.lower().strip(), User.is_active.is_(True))
        ).scalars().first()


def load_current_user(request: Request, session: Session) -> CurrentUser | None:
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        return None
    data = read_session_token(token)
    if not data:
        return None
    with system_scope():
        user = session.execute(select(User).where(User.id == data["uid"])).scalar_one_or_none()
        if not user or not user.is_active:
            return None
        tenant = session.execute(select(Tenant).where(Tenant.id == user.tenant_id)).scalar_one_or_none()
    if not tenant:
        return None
    lang = request.cookies.get("lang") or user.lang or "ar"
    return CurrentUser(user, tenant, lang)


async def require_user(request: Request, session: Session = Depends(get_db)) -> CurrentUser:
    cu = load_current_user(request, session)
    if cu is None:
        raise HTTPException(
            status_code=status.HTTP_303_SEE_OTHER,
            headers={"Location": "/login"},
        )
    return cu


def new_request_id() -> str:
    return secrets.token_hex(8)
