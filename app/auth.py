import hashlib
import hmac
import re
import secrets
import time

import bcrypt
from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.database import get_db
from app.models import AuthSession, User

settings = get_settings()
bearer_scheme = HTTPBearer(auto_error=False)
TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_-]{43}")


def password_digest(password: str, salt: bytes) -> bytes:
    return hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**15, r=8, p=3, maxmem=64 * 1024**2)


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    return f"scrypt${salt.hex()}${password_digest(password, salt).hex()}"


def verify_password(password: str, stored: str | None) -> bool:
    if stored is None:
        password_digest(password, b"\0" * 16)
        return False
    try:
        if stored.startswith(("$2a$", "$2b$", "$2y$")):
            return bcrypt.checkpw(password.encode("utf-8")[:72], stored.encode("ascii"))
        scheme, salt, digest = stored.split("$")
        return scheme == "scrypt" and hmac.compare_digest(password_digest(password, bytes.fromhex(salt)), bytes.fromhex(digest))
    except (ValueError, TypeError):
        return False


def admin_stamp() -> str:
    value = f"{settings.ADMIN_USERNAME}\0{settings.ADMIN_PASSWORD.get_secret_value()}"
    return hmac.digest(settings.SECRET_KEY.get_secret_value().encode("utf-8"), value.encode("utf-8"), "sha256").hex()


def session_error() -> HTTPException:
    return HTTPException(401, "Seans tugagan. Iltimos, qayta kiring.", headers={"WWW-Authenticate": "Bearer"})


async def create_session(db: AsyncSession, user: User | None) -> str:
    now = int(time.time())
    token = secrets.token_urlsafe(32)
    sqlite = db.get_bind().dialect.name == "sqlite"
    if sqlite:
        await db.execute(delete(AuthSession).where(AuthSession.expires_at <= now))
    if user is not None:
        active = await db.scalar(select(User.is_active).where(User.id == user.id).with_for_update())
        if not active:
            raise HTTPException(401, "Foydalanuvchi nomi yoki parol noto‘g‘ri.")
    if not sqlite:
        await db.execute(delete(AuthSession).where(AuthSession.expires_at <= now))
    db.add(AuthSession(
        token_digest=hashlib.sha256(token.encode("ascii")).hexdigest(),
        user_id=user.id if user is not None else None,
        admin_stamp=admin_stamp() if user is None else None,
        expires_at=now + settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
    ))
    await db.commit()
    return token


async def authenticate_bearer(token: str, db: AsyncSession) -> dict:
    if not TOKEN_PATTERN.fullmatch(token):
        raise session_error()
    digest = hashlib.sha256(token.encode("ascii")).hexdigest()
    result = await db.execute(
        select(AuthSession, User)
        .outerjoin(User, User.id == AuthSession.user_id)
        .where(AuthSession.token_digest == digest, AuthSession.expires_at > int(time.time()))
        .execution_options(populate_existing=True)
    )
    row = result.one_or_none()
    if row is None:
        raise session_error()
    session, user = row
    if session.user_id is None and session.admin_stamp and settings.ADMIN_IS_ACTIVE:
        if hmac.compare_digest(session.admin_stamp, admin_stamp()):
            return {"role": "admin", "username": settings.ADMIN_USERNAME, "user": None, "session": session}
    if user is not None and user.is_active:
        return {"role": "user", "username": user.username, "user": user, "session": session}
    raise session_error()


async def get_current_principal(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    db: AsyncSession = Depends(get_db),
) -> dict:
    if credentials is None:
        raise session_error()
    request.state.auth_token = credentials.credentials
    return await authenticate_bearer(credentials.credentials, db)


async def revoke_user_sessions(db: AsyncSession, user_id: int) -> None:
    await db.execute(delete(AuthSession).where(AuthSession.user_id == user_id))


async def require_admin(principal: dict = Depends(get_current_principal)) -> dict:
    if principal["role"] != "admin":
        raise HTTPException(403, "Bu amal uchun boshqaruvchi huquqi kerak.")
    return principal


async def require_user(principal: dict = Depends(get_current_principal)) -> User:
    user = principal["user"]
    if user is None:
        raise HTTPException(403, "Bu amal uchun foydalanuvchi hisobi kerak.")
    return user


def get_client_ip(request: Request) -> str | None:
    return request.client.host[:64] if request.client else None
