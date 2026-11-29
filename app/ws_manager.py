import asyncio
import time
from collections import defaultdict
from dataclasses import dataclass, field

from fastapi import HTTPException, WebSocket
from sqlalchemy import or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import authenticate_bearer
from app.database import AsyncSessionLocal
from app.models import Chat, ChatDelivery, Message


async def authorize_socket(db: AsyncSession, chat_id: int, token: str) -> tuple[int, int, int]:
    principal = await authenticate_bearer(token, db)
    user = principal["user"]
    if user is None:
        raise HTTPException(404)
    chat = await db.scalar(select(Chat).where(
        Chat.id == chat_id, or_(Chat.user_a_id == user.id, Chat.user_b_id == user.id),
    ))
    if chat is None:
        raise HTTPException(404)
    peer_id = chat.user_b_id if chat.user_a_id == user.id else chat.user_a_id
    return user.id, peer_id, principal["session"].expires_at


async def update_delivery(db: AsyncSession, chat_id: int, user_id: int, message_id: int) -> bool:
    target = await db.scalar(select(Message.id).where(
        Message.id == message_id, Message.chat_id == chat_id, Message.sender_id != user_id,
    ))
    if target is None:
        return False
    insert = sqlite_insert if db.get_bind().dialect.name == "sqlite" else pg_insert
    command = insert(ChatDelivery).values(chat_id=chat_id, user_id=user_id, message_id=message_id)
    command = command.on_conflict_do_update(
        index_elements=[ChatDelivery.chat_id, ChatDelivery.user_id],
        set_={"message_id": command.excluded.message_id},
        where=ChatDelivery.message_id < command.excluded.message_id,
    ).returning(ChatDelivery.message_id)
    updated = await db.scalar(command)
    await db.commit()
    return updated is not None


@dataclass(eq=False)
class Subscription:
    websocket: WebSocket
    token: str = field(repr=False)
    chat_id: int
    user_id: int
    peer_id: int
    expires_at: int
    send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    active: bool = True
    started: bool = False
    last_typing: float = 0
    events: int = 0
    window: float = field(default_factory=time.monotonic)


class ConnectionManager:
    def __init__(self) -> None:
        self.by_chat: dict[int, set[Subscription]] = defaultdict(set)
        self.by_user: dict[int, set[Subscription]] = defaultdict(set)

    async def connect(self, subscription: Subscription) -> bool:
        if len(self.by_user.get(subscription.user_id, ())) >= 12:
            await subscription.websocket.close(code=1013)
            return False
        chats = self.by_chat[subscription.chat_id]
        users = self.by_user[subscription.user_id]
        chats.add(subscription)
        users.add(subscription)
        try:
            await subscription.websocket.accept(subprotocol="xasanchat")
        except Exception:
            self.remove(subscription)
            raise
        return True

    def online(self, user_id: int) -> bool:
        return any(item.started for item in self.by_user.get(user_id, ()))

    def remove(self, subscription: Subscription) -> bool:
        if not subscription.active:
            return False
        subscription.active = False
        for registry, key in ((self.by_chat, subscription.chat_id), (self.by_user, subscription.user_id)):
            registry[key].discard(subscription)
            if not registry[key]:
                del registry[key]
        return subscription.started and not self.online(subscription.user_id)

    async def validate(self, subscription: Subscription) -> None:
        async with AsyncSessionLocal() as db:
            user_id, peer_id, _ = await authorize_socket(db, subscription.chat_id, subscription.token)
        if user_id != subscription.user_id or peer_id != subscription.peer_id:
            raise HTTPException(404)

    async def send(self, subscription: Subscription, payload: dict) -> bool:
        try:
            async with subscription.send_lock:
                if not subscription.active:
                    return False
                if not subscription.started and payload["event"] != "ready":
                    return False
                await self.validate(subscription)
                if subscription.active:
                    await asyncio.wait_for(subscription.websocket.send_json(payload), timeout=2)
                    return True
        except HTTPException as exc:
            await self.disconnect(subscription, 4001 if exc.status_code == 401 else 4004)
        except Exception:
            await self.disconnect(subscription, 1011)
        return False

    async def disconnect(self, subscription: Subscription, code: int | None = None) -> None:
        if not subscription.active:
            return
        went_offline = self.remove(subscription)
        if code is not None:
            try:
                async with subscription.send_lock:
                    await asyncio.wait_for(subscription.websocket.close(code=code), timeout=2)
            except Exception:
                pass
        if went_offline:
            await self.broadcast_presence(subscription.user_id)

    async def disconnect_user(self, user_id: int) -> None:
        for subscription in tuple(self.by_user.get(user_id, ())):
            await self.disconnect(subscription, 4001)

    async def disconnect_token(self, user_id: int, token: str) -> None:
        for subscription in tuple(self.by_user.get(user_id, ())):
            if subscription.token == token:
                await self.disconnect(subscription, 4001)

    async def broadcast_to_chat(self, chat_id: int, payload: dict, exclude_user: int | None = None) -> None:
        await asyncio.gather(*(
            self.send(item, payload) for item in tuple(self.by_chat.get(chat_id, ()))
            if item.user_id != exclude_user
        ))

    async def broadcast_presence(self, user_id: int) -> None:
        online = self.online(user_id)
        await asyncio.gather(*(
            self.send(item, {"event": "presence", "chat_id": item.chat_id, "user_id": user_id, "online": online})
            for subscribers in tuple(self.by_chat.values()) for item in tuple(subscribers)
            if item.peer_id == user_id and item.started
        ))


ws_manager = ConnectionManager()
