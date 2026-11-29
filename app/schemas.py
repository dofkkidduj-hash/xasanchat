import re
from datetime import datetime, timezone
from typing import Annotated
from urllib.parse import urlsplit
from fastapi import Path
from pydantic import AfterValidator, BaseModel, Field, field_validator, model_validator
from app.models import MessageType

USERNAME_REGEX = re.compile(r"^[a-z0-9_]{3,24}$")
MAX_RECORD_ID = 2_147_483_647
RecordId = Annotated[int, Path(ge=1, le=MAX_RECORD_ID)]


def normalize_username(value: str) -> str:
    return value.strip().removeprefix("@").lower()


def utc_timestamp(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


UtcTimestamp = Annotated[datetime, AfterValidator(utc_timestamp)]


class LoginRequest(BaseModel):
    username: str = Field(..., min_length=1, max_length=64)
    password: str = Field(..., min_length=1, max_length=128)


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    role: str
    user_id: int | None = None
    username: str


class AdminCreateUserRequest(BaseModel):
    first_name: str = Field(..., min_length=1, max_length=80)
    last_name: str = Field(..., min_length=1, max_length=80)
    username: str = Field(..., min_length=3, max_length=32)
    password: str = Field(..., min_length=8, max_length=128)

    @field_validator("first_name", "last_name")
    @classmethod
    def strip_names(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("Ism yoki familiya bo‘sh bo‘lishi mumkin emas.")
        return cleaned

    @field_validator("username")
    @classmethod
    def validate_username(cls, v: str) -> str:
        norm = normalize_username(v)
        if not USERNAME_REGEX.fullmatch(norm):
            raise ValueError(
                "Foydalanuvchi nomi 3–24 ta kichik lotin harfi, raqam yoki pastki chiziqdan iborat bo‘lishi kerak."
            )
        return norm

class AdminUserStatusRequest(BaseModel):
    is_active: bool


class UserPublicOut(BaseModel):
    id: int
    first_name: str
    last_name: str
    username: str
    is_active: bool

    model_config = {"from_attributes": True}


class OpenChatRequest(BaseModel):
    username: str = Field(..., min_length=3, max_length=32)

    @field_validator("username")
    @classmethod
    def norm_username(cls, v: str) -> str:
        norm = normalize_username(v)
        if not USERNAME_REGEX.fullmatch(norm):
            raise ValueError("Foydalanuvchi nomini to‘g‘ri kiriting.")
        return norm


class ChatOut(BaseModel):
    id: int
    peer: UserPublicOut
    created_at: UtcTimestamp
    delivered_through: int = 0


class SendTextMessageRequest(BaseModel):
    msg_type: MessageType = MessageType.TEXT
    cipher_payload: str = Field(..., min_length=1, max_length=20000)
    nonce_b64: str | None = Field(default=None, max_length=128)
    url: str | None = Field(default=None, max_length=2048)

    @field_validator("url")
    @classmethod
    def validate_safe_url(cls, v: str | None) -> str | None:
        if v is None or not v.strip():
            return None
        value = v.strip()
        if not re.search(r"[\s\\\x00-\x1f\x7f]", value):
            try:
                parsed = urlsplit(value)
                if (len(value) <= 2048 and parsed.scheme in ("http", "https") and parsed.hostname
                        and parsed.username is None and parsed.port != 0):
                    return value
            except ValueError:
                pass
        raise ValueError("Havola http:// yoki https:// bilan boshlanishi va manzili to‘g‘ri bo‘lishi kerak.")

    @model_validator(mode="after")
    def validate_message(self):
        if self.msg_type not in (MessageType.TEXT, MessageType.LINK) or not self.cipher_payload.strip():
            raise ValueError("Xabar matnini kiriting.")
        if self.msg_type == MessageType.LINK and self.url is None:
            self.url = self.validate_safe_url(self.cipher_payload)
        return self


class MediaOut(BaseModel):
    id: int
    original_filename: str
    mime_type: str
    size_bytes: int
    created_at: UtcTimestamp

    model_config = {"from_attributes": True}


class AdminMediaOut(MediaOut):
    msg_type: MessageType


class MessageOut(BaseModel):
    id: int
    chat_id: int
    sender_id: int
    msg_type: MessageType
    cipher_payload: str
    nonce_b64: str | None
    safe_url: str | None
    created_at: UtcTimestamp
    media: MediaOut | None = None

    model_config = {"from_attributes": True}
