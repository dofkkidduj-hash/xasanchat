import asyncio
import hmac
import json
import logging
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.auth import create_session, get_client_ip, get_current_principal, verify_password
from app.config import get_settings
from app.database import AsyncSessionLocal, Base, engine, get_db
from app.http_security import HttpSecurity
from app.models import ChatDelivery, User
from app.routes_admin import router as admin_router
from app.routes_chat import router as chat_router
from app.schemas import LoginRequest, TokenResponse
from app.ws_manager import Subscription, authorize_socket, update_delivery, ws_manager

settings = get_settings()
logger = logging.getLogger(__name__)
static_dir = Path(__file__).resolve().parent / "static"


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.login_windows = {}
    app.state.login_work = asyncio.Semaphore(4)
    async with engine.begin() as conn:
        if engine.dialect.name == "sqlite":
            await conn.execute(text("PRAGMA journal_mode=WAL"))
        await conn.run_sync(Base.metadata.create_all)
    try:
        yield
    finally:
        await engine.dispose()


app = FastAPI(
    title=settings.APP_NAME,
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    redirect_slashes=False,
)
app.add_middleware(HttpSecurity)


@app.exception_handler(StarletteHTTPException)
async def http_error(request: Request, exc: StarletteHTTPException):
    if detail := request.scope.get("xasanchat.body_limit"):
        return JSONResponse({"detail": detail}, status_code=413)
    if isinstance(exc, HTTPException) and isinstance(exc.detail, str) and exc.detail != "There was an error parsing the body":
        detail = exc.detail
    else:
        detail = {
            400: "So‘rov shakli noto‘g‘ri.",
            404: "So‘ralgan manba topilmadi.",
            405: "Bu amalni bajarib bo‘lmaydi.",
        }.get(exc.status_code, "So‘rovni bajarib bo‘lmadi.")
    return JSONResponse({"detail": detail}, status_code=exc.status_code, headers=exc.headers)


@app.exception_handler(RequestValidationError)
async def validation_error(request: Request, exc: RequestValidationError):
    return JSONResponse({"detail": "Kiritilgan ma’lumotlarni tekshiring."}, status_code=422)


@app.get("/")
async def root_ui():
    return FileResponse(static_dir / "index.html")


@app.get("/health")
async def health_check():
    return {"holat": "ishlamoqda"}


def check_login_rate(request: Request) -> None:
    login_windows: dict[str, tuple[float, int]] = request.app.state.login_windows
    now = time.monotonic()
    ip = get_client_ip(request) or "mahalliy"
    if len(login_windows) >= 4096:
        for key, (until, _) in tuple(login_windows.items()):
            if now >= until:
                del login_windows[key]
    until, attempts = login_windows.get(ip, (now + 60, 0))
    if now >= until:
        until, attempts = now + 60, 0
    if attempts >= 12 or (ip not in login_windows and len(login_windows) >= 4096):
        raise HTTPException(429, "Urinishlar soni oshib ketdi. Bir daqiqadan keyin qayta urinib ko‘ring.",
                            headers={"Retry-After": "60"})
    login_windows[ip] = (until, attempts + 1)


@app.post("/auth/login", response_model=TokenResponse)
async def login(payload: LoginRequest, request: Request, db: AsyncSession = Depends(get_db)):
    check_login_rate(request)
    username = payload.username.strip().lstrip("@").lower()
    is_admin = username == settings.ADMIN_USERNAME
    user = None
    async with request.app.state.login_work:
        if is_admin:
            verified = hmac.compare_digest(payload.password.encode("utf-8"),
                                           settings.ADMIN_PASSWORD.get_secret_value().encode("utf-8"))
            if not verified:
                await run_in_threadpool(verify_password, payload.password, None)
            verified = verified and settings.ADMIN_IS_ACTIVE
        else:
            user = await db.scalar(select(User).where(User.username == username))
            verified = await run_in_threadpool(verify_password, payload.password, user.password_hash if user else None)
            if user is not None:
                await db.refresh(user, ["is_active"])
            verified = verified and user is not None and user.is_active
    if not verified:
        raise HTTPException(401, "Foydalanuvchi nomi yoki parol noto‘g‘ri.")

    token = await create_session(db, user)
    return TokenResponse(access_token=token, role="admin" if is_admin else "user",
                         user_id=user.id if user else None, username=username)


@app.get("/auth/session")
async def session_info(principal: dict = Depends(get_current_principal)):
    user = principal["user"]
    return {"role": principal["role"], "username": principal["username"], "user_id": user.id if user else None}


@app.post("/auth/logout", status_code=204)
async def logout(request: Request, principal: dict = Depends(get_current_principal), db: AsyncSession = Depends(get_db)):
    user = principal["user"]
    await db.delete(principal["session"])
    await db.commit()
    if user is not None:
        await ws_manager.disconnect_token(user.id, request.state.auth_token)
    return Response(status_code=204)


@app.websocket("/ws/chats/{chat_id}")
async def chat_websocket(websocket: WebSocket, chat_id: int):
    protocols = websocket.scope.get("subprotocols", [])
    origin = websocket.headers.get("origin")
    expected_origin = settings.PUBLIC_ORIGIN or (
        f"{'https' if websocket.url.scheme == 'wss' else 'http'}://{websocket.headers.get('host', '')}"
    )
    if origin is not None and origin != expected_origin:
        await websocket.close(code=4003)
        return
    if len(protocols) != 2 or protocols[0] != "xasanchat" or not protocols[1].startswith("bearer."):
        await websocket.close(code=4001)
        return
    if not 1 <= chat_id <= 2_147_483_647:
        await websocket.close(code=4004)
        return

    token = protocols[1][len("bearer."):]
    subscription = None
    try:
        async with AsyncSessionLocal() as db:
            user_id, peer_id, expires_at = await authorize_socket(db, chat_id, token)
            delivered = await db.scalar(select(ChatDelivery.message_id).where(
                ChatDelivery.chat_id == chat_id, ChatDelivery.user_id == peer_id,
            ))
        subscription = Subscription(websocket, token, chat_id, user_id, peer_id, expires_at)
        if not await ws_manager.connect(subscription):
            return
        was_online = ws_manager.online(user_id)
        if not await ws_manager.send(subscription, {
            "event": "ready", "chat_id": chat_id, "online": ws_manager.online(peer_id),
            "delivered_through": delivered or 0,
        }):
            return
        subscription.started = True
        if not was_online:
            await ws_manager.broadcast_presence(user_id)
        await receive_chat_events(subscription)
    except WebSocketDisconnect:
        pass
    except HTTPException as exc:
        code = 4001 if exc.status_code == 401 else 4004
        if subscription is None:
            await websocket.close(code=code)
        else:
            await ws_manager.disconnect(subscription, code)
    except Exception as exc:
        logger.warning("XasanChat WebSocket xatosi: %s", type(exc).__name__)
        if subscription is None:
            await websocket.close(code=1011)
        else:
            await ws_manager.disconnect(subscription, 1011)
    finally:
        if subscription is not None and subscription.started:
            await ws_manager.disconnect(subscription)


async def receive_chat_events(subscription: Subscription) -> None:
    websocket = subscription.websocket
    chat_id = subscription.chat_id
    user_id = subscription.user_id
    while subscription.active:
        remaining = subscription.expires_at - time.time()
        if remaining <= 0:
            await ws_manager.disconnect(subscription, 4001)
            return
        try:
            frame = await asyncio.wait_for(websocket.receive(), timeout=min(remaining, 15))
        except TimeoutError:
            await ws_manager.validate(subscription)
            continue
        if frame["type"] == "websocket.disconnect":
            return

        now = time.monotonic()
        if now - subscription.window >= 10:
            subscription.window = now
            subscription.events = 0
        subscription.events += 1
        text = frame.get("text")
        if text is None or len(text) > 1024 or subscription.events > 35:
            await ws_manager.disconnect(subscription, 1008)
            return
        try:
            message = json.loads(text)
        except (ValueError, RecursionError):
            message = None
        if not isinstance(message, dict):
            await ws_manager.disconnect(subscription, 1008)
            return

        await ws_manager.validate(subscription)
        event = message.get("event")
        if event == "ping":
            await ws_manager.send(subscription, {"event": "pong"})
        elif event == "typing" and now - subscription.last_typing >= 1.5:
            subscription.last_typing = now
            await ws_manager.broadcast_to_chat(chat_id, {
                "event": "typing", "chat_id": chat_id, "user_id": user_id,
            }, exclude_user=user_id)
        elif event == "received":
            message_id = message.get("message_id")
            if type(message_id) is int and 1 <= message_id <= 2_147_483_647:
                async with AsyncSessionLocal() as db:
                    await authorize_socket(db, chat_id, subscription.token)
                    updated = await update_delivery(db, chat_id, user_id, message_id)
                if updated:
                    await ws_manager.broadcast_to_chat(chat_id, {
                        "event": "delivered", "chat_id": chat_id, "user_id": user_id, "message_id": message_id,
                    }, exclude_user=user_id)


app.include_router(admin_router)
app.include_router(chat_router)
app.mount("/static", StaticFiles(directory=static_dir, check_dir=False), name="static")
