import base64
import binascii
import hashlib
import re
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, ValidationError
from pydantic_settings import BaseSettings, SettingsConfigDict

MAX_MEDIA_BYTES = 50 * 1024 * 1024


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", hide_input_in_errors=True)

    APP_NAME: str = "XasanChat"
    SECRET_KEY: SecretStr
    ACCESS_TOKEN_EXPIRE_MINUTES: int = Field(default=480, ge=1, le=1440)
    ADMIN_USERNAME: str = "xasan_admin"
    ADMIN_PASSWORD: SecretStr
    ADMIN_IS_ACTIVE: bool = True
    DATABASE_URL: str = "sqlite+aiosqlite:///./data/xasanchat_local.db"
    MEDIA_DIR: Path = Path("data/media")
    MEDIA_MASTER_KEY: SecretStr | None = None
    PUBLIC_ORIGIN: str | None = None
    RAILWAY_PUBLIC_DOMAIN: str | None = None

    @property
    def media_master_key(self) -> bytes:
        if self.MEDIA_MASTER_KEY is None:
            return hashlib.sha256(self.SECRET_KEY.get_secret_value().encode("utf-8")).digest()
        return base64.b64decode(self.MEDIA_MASTER_KEY.get_secret_value(), validate=True)

    @property
    def async_database_url(self) -> str:
        url = self.DATABASE_URL
        if url.startswith(("postgres://", "postgresql://")):
            return "postgresql+asyncpg://" + url.split("://", 1)[1]
        if url.startswith("sqlite://"):
            return "sqlite+aiosqlite://" + url.split("://", 1)[1]
        return url


@lru_cache
def get_settings() -> Settings:
    try:
        settings = Settings()
    except ValidationError:
        raise RuntimeError("XasanChat sozlamalarini tekshiring.") from None

    key = settings.SECRET_KEY.get_secret_value()
    password = settings.ADMIN_PASSWORD.get_secret_value()
    if len(key.encode("utf-8")) < 32 or key == "change-this-to-a-very-long-random-secret-key-2026":
        raise RuntimeError("SECRET_KEY uchun kamida 32 baytli tasodifiy kalit kiriting.")
    if not 12 <= len(password) <= 128 or password == "ChangeAdminPassword123!":
        raise RuntimeError("ADMIN_PASSWORD uchun 12–128 belgili kuchli parol kiriting.")
    settings.ADMIN_USERNAME = settings.ADMIN_USERNAME.strip().lower()
    if not re.fullmatch(r"[a-z0-9_]{3,24}", settings.ADMIN_USERNAME):
        raise RuntimeError("ADMIN_USERNAME sozlamasini tekshiring.")
    try:
        if len(settings.media_master_key) != 32:
            raise ValueError
    except (ValueError, binascii.Error):
        raise RuntimeError("MEDIA_MASTER_KEY uchun 32 baytli kalitni Base64 shaklida kiriting.") from None
    public_origin = settings.PUBLIC_ORIGIN
    if not public_origin and settings.RAILWAY_PUBLIC_DOMAIN:
        public_origin = f"https://{settings.RAILWAY_PUBLIC_DOMAIN}"
    if public_origin:
        origin = urlsplit(public_origin.rstrip("/"))
        if origin.scheme not in {"http", "https"} or not origin.hostname or any(
            (origin.path, origin.query, origin.fragment, origin.username, origin.password)
        ):
            raise RuntimeError("PUBLIC_ORIGIN uchun ilovaning to‘liq manzilini kiriting.")
        settings.PUBLIC_ORIGIN = f"{origin.scheme}://{origin.netloc.lower()}"
    settings.MEDIA_DIR.mkdir(parents=True, exist_ok=True)
    return settings
