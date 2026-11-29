import asyncio

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import authenticate_bearer, get_client_ip, hash_password, require_admin, revoke_user_sessions
from app.config import get_settings
from app.database import get_db
from app.models import AdminAuditLog, Chat, MediaAsset, Message, MessageType, User
from app.routes_chat import VISUAL_TYPES, load_media_content, media_response
from app.schemas import AdminCreateUserRequest, AdminMediaOut, AdminUserStatusRequest, MediaOut, RecordId, UserPublicOut
from app.ws_manager import ws_manager

router = APIRouter(prefix="/admin")
settings = get_settings()
TAKEN_USERNAME = "Bu foydalanuvchi nomi band."


@router.post("/users", response_model=UserPublicOut, status_code=status.HTTP_201_CREATED)
async def create_user_by_admin(
    payload: AdminCreateUserRequest,
    request: Request,
    admin: dict = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    existing = await db.scalar(select(User.id).where(User.username == payload.username))
    if existing is not None or payload.username == settings.ADMIN_USERNAME.lower():
        raise HTTPException(409, TAKEN_USERNAME)

    password_hash = await asyncio.to_thread(hash_password, payload.password)
    await authenticate_bearer(request.state.auth_token, db)
    new_user = User(
        first_name=payload.first_name,
        last_name=payload.last_name,
        username=payload.username,
        password_hash=password_hash,
        is_active=True,
    )
    db.add(new_user)
    try:
        await db.flush()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(409, TAKEN_USERNAME) from None
    db.add(
        AdminAuditLog(
            admin_username=admin["username"],
            action="CREATE_USER",
            target_user_id=new_user.id,
            ip_address=get_client_ip(request),
        )
    )
    await db.commit()
    return new_user


@router.get("/users", response_model=list[UserPublicOut])
async def list_users_for_admin(
    admin: dict = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    return list(await db.scalars(select(User).order_by(User.id.desc())))


@router.patch("/users/{user_id}/status", response_model=UserPublicOut)
async def update_user_status(
    user_id: RecordId,
    payload: AdminUserStatusRequest,
    request: Request,
    admin: dict = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    user = await db.scalar(select(User).where(User.id == user_id).with_for_update())
    if user is None:
        raise HTTPException(404, "Foydalanuvchi topilmadi.")

    user.is_active = payload.is_active
    if not payload.is_active:
        await revoke_user_sessions(db, user_id)

    db.add(
        AdminAuditLog(
            admin_username=admin["username"],
            action="SET_USER_ACTIVE" if payload.is_active else "BLOCK_USER",
            target_user_id=user_id,
            ip_address=get_client_ip(request),
        )
    )
    await db.commit()
    if not payload.is_active:
        await ws_manager.disconnect_user(user_id)
    return user


def _visual_media():
    return (
        select(MediaAsset, Message.msg_type)
        .join(Message, (Message.id == MediaAsset.message_id) & (Message.chat_id == MediaAsset.chat_id))
        .where(Message.msg_type.in_(VISUAL_TYPES))
    )


@router.get("/chats/{chat_id}/media", response_model=list[AdminMediaOut])
async def list_chat_media_for_admin(
    chat_id: RecordId,
    request: Request,
    admin: dict = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    if await db.scalar(select(Chat.id).where(Chat.id == chat_id)) is None:
        raise HTTPException(404, "Suhbat topilmadi.")

    rows = await db.execute(
        _visual_media().where(MediaAsset.chat_id == chat_id).order_by(MediaAsset.id.desc())
    )
    assets = [
        AdminMediaOut(**MediaOut.model_validate(asset).model_dump(), msg_type=msg_type)
        for asset, msg_type in rows
    ]
    db.add(
        AdminAuditLog(
            admin_username=admin["username"],
            action="VIEW_CHAT_MEDIA_LIST",
            target_chat_id=chat_id,
            ip_address=get_client_ip(request),
            details=f"count={len(assets)}",
        )
    )
    await db.commit()
    return assets


async def _get_visual_media(db: AsyncSession, media_id: int) -> tuple[MediaAsset, MessageType]:
    row = (
        await db.execute(
            _visual_media().join(Chat, Chat.id == MediaAsset.chat_id).where(MediaAsset.id == media_id)
        )
    ).one_or_none()
    if row is None:
        raise HTTPException(404, "Fayl topilmadi.")
    return row[0], row[1]


async def _serve_visual_media(
    media_id: int,
    request: Request,
    admin: dict,
    db: AsyncSession,
    *,
    download: bool,
):
    asset, msg_type = await _get_visual_media(db, media_id)
    data, mime = await load_media_content(asset, msg_type)
    await authenticate_bearer(request.state.auth_token, db)
    db.add(
        AdminAuditLog(
            admin_username=admin["username"],
            action="DOWNLOAD_MEDIA" if download else "VIEW_MEDIA",
            target_chat_id=asset.chat_id,
            target_media_id=media_id,
            ip_address=get_client_ip(request),
        )
    )
    await db.commit()
    return media_response(data, mime, asset.original_filename if download else None)


@router.get("/media/{media_id}/view")
async def admin_view_media(
    media_id: RecordId,
    request: Request,
    admin: dict = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    return await _serve_visual_media(media_id, request, admin, db, download=False)


@router.get("/media/{media_id}/download")
async def admin_download_media(
    media_id: RecordId,
    request: Request,
    admin: dict = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    return await _serve_visual_media(media_id, request, admin, db, download=True)

