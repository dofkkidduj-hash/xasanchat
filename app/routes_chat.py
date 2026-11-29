import asyncio
import logging
import unicodedata
from pathlib import PurePosixPath
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from python_multipart.exceptions import MultipartParseError
from sqlalchemy import or_, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from starlette.datastructures import UploadFile
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.auth import authenticate_bearer, require_user
from app.config import MAX_MEDIA_BYTES
from app.crypto_utils import encrypt_media_for_storage, read_stored_media, remove_stored_media
from app.database import get_db
from app.models import Chat, ChatDelivery, MediaAsset, Message, MessageType, User
from app.schemas import (
    ChatOut,
    MAX_RECORD_ID,
    MediaOut,
    MessageOut,
    OpenChatRequest,
    RecordId,
    SendTextMessageRequest,
    UserPublicOut,
    USERNAME_REGEX,
    normalize_username,
)
from app.ws_manager import ws_manager

router = APIRouter()
logger = logging.getLogger(__name__)
MEDIA_TYPES = frozenset((MessageType.IMAGE, MessageType.VIDEO, MessageType.VIDEO_NOTE, MessageType.VOICE))
VISUAL_TYPES = (MessageType.IMAGE, MessageType.VIDEO, MessageType.VIDEO_NOTE)
MEDIA_FORMATS = {
    "image/jpeg": ".jpg", "image/png": ".png", "image/gif": ".gif", "image/webp": ".webp",
    "image/bmp": ".bmp", "image/tiff": ".tiff", "image/x-icon": ".ico", "image/avif": ".avif",
    "image/heic": ".heic", "video/mp4": ".mp4", "video/quicktime": ".mov", "video/webm": ".webm",
    "video/x-matroska": ".mkv", "video/x-msvideo": ".avi", "video/3gpp": ".3gp",
    "video/ogg": ".ogv", "video/mpeg": ".mpeg", "audio/ogg": ".ogg", "audio/mpeg": ".mp3",
    "audio/mp4": ".m4a", "audio/webm": ".webm", "audio/aac": ".aac", "audio/wav": ".wav",
    "audio/flac": ".flac", "audio/aiff": ".aiff",
}


def _container_brand(data: bytes) -> bytes:
    if len(data) >= 16 and data[4:8] == b"ftyp":
        return data[8:12]
    return b""


def _detect_mime(data: bytes, msg_type: MessageType) -> str | None:
    brand = _container_brand(data)
    riff_type = data[8:12] if data.startswith(b"RIFF") else b""
    if msg_type == MessageType.IMAGE:
        if data.startswith(b"\xff\xd8\xff"):
            return "image/jpeg"
        if data.startswith(b"\x89PNG\r\n\x1a\n"):
            return "image/png"
        if data.startswith((b"GIF87a", b"GIF89a")):
            return "image/gif"
        if riff_type == b"WEBP":
            return "image/webp"
        if data.startswith(b"BM"):
            return "image/bmp"
        if data.startswith((b"II*\x00", b"MM\x00*")):
            return "image/tiff"
        if data.startswith(b"\x00\x00\x01\x00"):
            return "image/x-icon"
        if brand in (b"avif", b"avis"):
            return "image/avif"
        if brand in (b"heic", b"heix", b"hevc", b"hevx", b"mif1", b"msf1"):
            return "image/heic"
        return None

    if msg_type == MessageType.VOICE:
        if data.startswith(b"OggS"):
            return "audio/ogg"
        if data.startswith(b"\x1a\x45\xdf\xa3"):
            return "audio/webm"
        if brand:
            return "audio/mp4"
        if riff_type == b"WAVE":
            return "audio/wav"
        if data.startswith(b"fLaC"):
            return "audio/flac"
        if data.startswith(b"FORM") and data[8:12] in (b"AIFF", b"AIFC"):
            return "audio/aiff"
        if len(data) >= 2 and data[0] == 0xFF and data[1] & 0xF6 == 0xF0:
            return "audio/aac"
        if data.startswith(b"ID3") or (len(data) >= 2 and data[0] == 0xFF and data[1] & 0xE0 == 0xE0):
            return "audio/mpeg"
        return None

    if msg_type in (MessageType.VIDEO, MessageType.VIDEO_NOTE):
        if data.startswith(b"\x1a\x45\xdf\xa3"):
            return "video/x-matroska" if b"matroska" in data[:256] else "video/webm"
        if brand:
            if brand == b"qt  ":
                return "video/quicktime"
            if brand.startswith(b"3g"):
                return "video/3gpp"
            return "video/mp4"
        if riff_type == b"AVI ":
            return "video/x-msvideo"
        if data.startswith(b"OggS"):
            return "video/ogg"
        if data.startswith((b"\x00\x00\x01\xba", b"\x00\x00\x01\xb3")):
            return "video/mpeg"
    return None


def _safe_filename(original: str | None, mime: str) -> str:
    provided = PurePosixPath((original or "").replace("\\", "/")).name
    stem = PurePosixPath(provided).stem
    clean = "".join(
        character for character in stem
        if not unicodedata.category(character).startswith("C") and character not in '<>:"|?*'
    )
    return (clean.strip(" .")[:140] or "fayl") + MEDIA_FORMATS[mime]


def membership(user_id: int):
    return or_(Chat.user_a_id == user_id, Chat.user_b_id == user_id)


async def _get_authorized_chat(db: AsyncSession, chat_id: int, user_id: int, *, lock: bool = False) -> Chat:
    query = select(Chat).where(Chat.id == chat_id, membership(user_id))
    if lock:
        query = query.with_for_update()
    chat = await db.scalar(query)
    if chat is None:
        raise HTTPException(404, "Suhbat topilmadi.")
    return chat


def _message_out(message: Message, asset: MediaAsset | None = None) -> MessageOut:
    return MessageOut(
        id=message.id,
        chat_id=message.chat_id,
        sender_id=message.sender_id,
        msg_type=message.msg_type,
        cipher_payload=message.cipher_payload,
        nonce_b64=message.nonce_b64,
        safe_url=message.safe_url,
        created_at=message.created_at,
        media=MediaOut.model_validate(asset) if asset is not None and asset.chat_id == message.chat_id else None,
    )


async def _broadcast_message(chat_id: int, message: MessageOut) -> None:
    await ws_manager.broadcast_to_chat(
        chat_id, {"event": "new_message", "message": message.model_dump(mode="json")}
    )


@router.get("/users/search", response_model=UserPublicOut)
async def search_user_by_exact_username(
    username: str = Query(..., min_length=3, max_length=32),
    current_user: User = Depends(require_user),
    db: AsyncSession = Depends(get_db),
):
    norm = normalize_username(username)
    target = None
    if USERNAME_REGEX.fullmatch(norm):
        target = await db.scalar(select(User).where(User.username == norm, User.is_active.is_(True)))
    if target is None or target.id == current_user.id:
        raise HTTPException(404, "Foydalanuvchi topilmadi.")
    return target


@router.post("/chats/open", response_model=ChatOut, status_code=status.HTTP_201_CREATED)
async def open_or_get_chat(
    payload: OpenChatRequest,
    current_user: User = Depends(require_user),
    db: AsyncSession = Depends(get_db),
):
    peer = await db.scalar(select(User).where(User.username == payload.username, User.is_active.is_(True)))
    if peer is None:
        raise HTTPException(404, "Foydalanuvchi topilmadi.")
    if peer.id == current_user.id:
        raise HTTPException(400, "O‘zingiz bilan suhbat ocha olmaysiz.")

    peer_info = UserPublicOut.model_validate(peer)
    user_a_id, user_b_id = sorted((current_user.id, peer.id))
    query = select(Chat).where(Chat.user_a_id == user_a_id, Chat.user_b_id == user_b_id)
    chat = await db.scalar(query)
    if chat is None:
        chat = Chat(user_a_id=user_a_id, user_b_id=user_b_id)
        db.add(chat)
        try:
            await db.commit()
        except IntegrityError:
            await db.rollback()
            chat = await db.scalar(query)
            if chat is None:
                raise
    return ChatOut(id=chat.id, peer=peer_info, created_at=chat.created_at)


@router.get("/chats", response_model=list[ChatOut])
async def my_chats(
    current_user: User = Depends(require_user),
    db: AsyncSession = Depends(get_db),
):
    user_id = current_user.id
    rows = await db.execute(
        select(Chat, User, ChatDelivery.message_id)
        .join(User, or_(
            (Chat.user_a_id == user_id) & (User.id == Chat.user_b_id),
            (Chat.user_b_id == user_id) & (User.id == Chat.user_a_id),
        ))
        .outerjoin(ChatDelivery, (ChatDelivery.chat_id == Chat.id) & (ChatDelivery.user_id == User.id))
        .where(membership(user_id))
        .order_by(Chat.id.desc())
    )
    return [
        ChatOut(id=chat.id, peer=UserPublicOut.model_validate(peer), created_at=chat.created_at,
                delivered_through=receipt or 0)
        for chat, peer, receipt in rows
    ]


@router.get("/chats/{chat_id}/messages", response_model=list[MessageOut])
async def get_chat_messages(
    chat_id: RecordId,
    after_id: int | None = Query(default=None, ge=0, le=MAX_RECORD_ID),
    before_id: int | None = Query(default=None, ge=1, le=MAX_RECORD_ID),
    limit: int = Query(default=100, ge=1, le=200),
    current_user: User = Depends(require_user),
    db: AsyncSession = Depends(get_db),
):
    await _get_authorized_chat(db, chat_id, current_user.id)
    if after_id is not None and before_id is not None:
        raise HTTPException(400, "Xabarlar oralig‘i noto‘g‘ri.")

    query = select(Message).options(selectinload(Message.media_asset)).where(Message.chat_id == chat_id)
    if after_id is not None:
        query = query.where(Message.id > after_id).order_by(Message.id.asc())
    else:
        if before_id is not None:
            query = query.where(Message.id < before_id)
        query = query.order_by(Message.id.desc())
    messages = list(await db.scalars(query.limit(limit)))
    if after_id is None:
        messages.reverse()
    return [_message_out(message, message.media_asset) for message in messages]


@router.post("/chats/{chat_id}/messages", response_model=MessageOut, status_code=status.HTTP_201_CREATED)
async def send_text_or_link_message(
    chat_id: RecordId,
    payload: SendTextMessageRequest,
    request: Request,
    current_user: User = Depends(require_user),
    db: AsyncSession = Depends(get_db),
):
    user_id = current_user.id
    await _get_authorized_chat(db, chat_id, user_id, lock=True)
    await authenticate_bearer(request.state.auth_token, db)
    message = Message(
        chat_id=chat_id,
        sender_id=user_id,
        msg_type=payload.msg_type,
        cipher_payload=payload.cipher_payload,
        nonce_b64=payload.nonce_b64,
        safe_url=payload.url,
    )
    db.add(message)
    await db.flush()
    output = _message_out(message)
    await db.commit()
    await _broadcast_message(chat_id, output)
    return output


async def _parse_media(request: Request) -> tuple[MessageType, str, str | None, str | None, bytes]:
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if content_type != "multipart/form-data":
        raise HTTPException(415, "Fayl biriktirish shakli yaroqsiz.")
    try:
        async with request.form(max_files=1, max_fields=3) as form:
            fields = tuple(form.multi_items())
            if len(fields) != len(form) or set(form) - {"file", "msg_type", "cipher_payload", "nonce_b64"}:
                raise HTTPException(400, "Fayl biriktirish shakli yaroqsiz.")

            file = form.get("file")
            msg_type = form.get("msg_type")
            payload = form.get("cipher_payload", "")
            nonce = form.get("nonce_b64")
            if not isinstance(file, UploadFile) or msg_type not in MEDIA_TYPES:
                raise HTTPException(400, "Biriktirilgan fayl turini tekshiring.")
            if not isinstance(payload, str) or len(payload) > 20_000 or (
                nonce is not None and (not isinstance(nonce, str) or len(nonce) > 128)
            ):
                raise HTTPException(400, "Biriktirma ma’lumotlari yaroqsiz.")

            if file.size is not None and file.size > MAX_MEDIA_BYTES:
                raise HTTPException(413, "Fayl hajmi 50 MB dan oshmasligi kerak.")
            raw = await file.read(MAX_MEDIA_BYTES + 1)
            if len(raw) > MAX_MEDIA_BYTES:
                raise HTTPException(413, "Fayl hajmi 50 MB dan oshmasligi kerak.")
            if not raw:
                raise HTTPException(400, "Biriktirilgan fayl bo‘sh.")
            return MessageType(msg_type), payload, nonce, file.filename, raw
    except StarletteHTTPException as exc:
        if isinstance(exc, HTTPException) or exc.status_code == 413:
            raise
        raise HTTPException(400, "Fayl biriktirish shakli yaroqsiz.") from None
    except MultipartParseError:
        raise HTTPException(400, "Fayl biriktirish shakli yaroqsiz.") from None


@router.post("/chats/{chat_id}/media", response_model=MessageOut, status_code=status.HTTP_201_CREATED)
async def send_media_message(
    chat_id: RecordId,
    request: Request,
    current_user: User = Depends(require_user),
    db: AsyncSession = Depends(get_db),
):
    user_id = current_user.id
    await _get_authorized_chat(db, chat_id, user_id)
    await db.rollback()
    msg_type, cipher_payload, nonce, original_filename, raw = await _parse_media(request)
    mime = _detect_mime(raw, msg_type)
    if mime is None:
        raise HTTPException(415, "Bu fayl shaklini yuborish mumkin emas.")
    await authenticate_bearer(request.state.auth_token, db)
    await db.rollback()

    stored_name, _, wrapped_key = await asyncio.to_thread(encrypt_media_for_storage, raw)
    committing = False
    try:
        await _get_authorized_chat(db, chat_id, user_id, lock=True)
        await authenticate_bearer(request.state.auth_token, db)
        message = Message(
            chat_id=chat_id,
            sender_id=user_id,
            msg_type=msg_type,
            cipher_payload=cipher_payload or "",
            nonce_b64=nonce,
        )
        db.add(message)
        await db.flush()
        asset = MediaAsset(
            message_id=message.id,
            chat_id=chat_id,
            original_filename=_safe_filename(original_filename, mime),
            mime_type=mime,
            size_bytes=len(raw),
            stored_filename=stored_name,
            wrapped_file_key_b64=wrapped_key,
        )
        db.add(asset)
        await db.flush()
        output = _message_out(message, asset)
        committing = True
        await db.commit()
    except BaseException:
        await _discard_failed_upload(db, chat_id, stored_name, committing)
        raise

    await _broadcast_message(chat_id, output)
    return output


async def _discard_failed_upload(db: AsyncSession, chat_id: int, stored_name: str, committing: bool) -> None:
    try:
        if committing:
            await db.rollback()
            # Kutayotgan yozuv yakunlangach, faylga bog‘langan qatorni qayta tekshiramiz.
            if db.get_bind().dialect.name == "sqlite":
                await db.execute(text("BEGIN IMMEDIATE"))
            else:
                await db.scalar(select(Chat.id).where(Chat.id == chat_id).with_for_update())
            media_id = await db.scalar(select(MediaAsset.id).where(MediaAsset.stored_filename == stored_name))
            if media_id is not None:
                return
        await asyncio.to_thread(remove_stored_media, stored_name)
    except Exception:
        logger.warning("Yuklanishi uzilgan faylni tekshirib bo‘lmadi.")


async def load_media_content(asset: MediaAsset, msg_type: MessageType) -> tuple[bytes, str]:
    try:
        data = await asyncio.to_thread(
            read_stored_media, asset.stored_filename, asset.wrapped_file_key_b64, asset.size_bytes
        )
    except Exception:
        raise HTTPException(500, "Bu faylni ochib bo‘lmadi.") from None
    mime = _detect_mime(data, msg_type)
    if mime is None:
        raise HTTPException(415, "Bu fayl shaklini ochish mumkin emas.")
    return data, mime


def media_response(data: bytes, mime: str, filename: str | None = None) -> Response:
    disposition = "inline"
    if filename is not None:
        safe_name = _safe_filename(filename, mime)
        disposition = f"""attachment; filename="fayl{MEDIA_FORMATS[mime]}"; filename*=UTF-8''{quote(safe_name)}"""
    return Response(
        content=data,
        media_type=mime,
        headers={
            "Content-Disposition": disposition,
            "Cache-Control": "no-store, private",
            "Cross-Origin-Resource-Policy": "same-origin",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get("/media/{media_id}/view")
async def view_media_inline_only(
    media_id: RecordId,
    request: Request,
    current_user: User = Depends(require_user),
    db: AsyncSession = Depends(get_db),
):
    user_id = current_user.id
    result = await db.execute(
        select(MediaAsset, Message.msg_type)
        .join(Message, (Message.id == MediaAsset.message_id) & (Message.chat_id == MediaAsset.chat_id))
        .join(Chat, Chat.id == MediaAsset.chat_id)
        .where(MediaAsset.id == media_id, membership(user_id))
    )
    row = result.one_or_none()
    if row is None:
        raise HTTPException(404, "Fayl topilmadi.")
    asset, msg_type = row
    chat_id = asset.chat_id
    data, mime = await load_media_content(asset, msg_type)
    await authenticate_bearer(request.state.auth_token, db)
    await _get_authorized_chat(db, chat_id, user_id)
    return media_response(data, mime)

