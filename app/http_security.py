import logging
import re

from starlette.datastructures import Headers, MutableHeaders
from starlette.formparsers import MultiPartException
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.config import MAX_MEDIA_BYTES, get_settings

UPLOAD_ERROR = "Fayl hajmi 50 MB dan oshmasligi kerak."
SERVER_ERROR = "Xizmatda xatolik yuz berdi. Iltimos, keyinroq qayta urinib ko‘ring."
UPLOAD_PATH = re.compile(r"/chats/[0-9]+/media/?")
SAFE_HOST = re.compile(r"[A-Za-z0-9.\[\]:-]+")
logger = logging.getLogger(__name__)


class HttpSecurity:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        upload = scope["method"] == "POST" and bool(UPLOAD_PATH.fullmatch(scope["path"]))
        limit = MAX_MEDIA_BYTES + 64 * 1024 if upload else 128 * 1024
        limit_error = UPLOAD_ERROR if upload else "So‘rov hajmi ruxsat etilgan chegaradan oshdi."
        started = False
        size = 0

        async def limited_receive() -> Message:
            nonlocal size
            message = await receive()
            size += len(message.get("body", b""))
            if size > limit:
                scope["xasanchat.body_limit"] = limit_error
                raise MultiPartException(limit_error)
            return message

        async def secure_send(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                response_headers = MutableHeaders(scope=message)
                origin = get_settings().PUBLIC_ORIGIN
                host = headers.get("host", "")
                scheme = scope.get("scheme", "http")
                if origin:
                    scheme, host = origin.split("://", 1)
                socket_origin = ""
                if SAFE_HOST.fullmatch(host):
                    socket_origin = f" {'wss' if scheme == 'https' else 'ws'}://{host}"
                response_headers["Content-Security-Policy"] = (
                    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' blob:; "
                    "media-src blob:; font-src 'self'; frame-ancestors 'none'; "
                    f"base-uri 'none'; form-action 'none'; connect-src 'self'{socket_origin}"
                )
                response_headers["Cache-Control"] = "no-store, private"
                response_headers["X-Content-Type-Options"] = "nosniff"
                response_headers["X-Frame-Options"] = "DENY"
                response_headers["Referrer-Policy"] = "no-referrer"
                response_headers["Permissions-Policy"] = "camera=(self), microphone=(self), display-capture=()"
                if scheme == "https":
                    response_headers["Strict-Transport-Security"] = "max-age=31536000"
            await send(message)

        content_length = headers.get("content-length")
        if content_length:
            if not content_length.isascii() or not content_length.isdecimal():
                await JSONResponse({"detail": "So‘rov shakli noto‘g‘ri."}, status_code=400)(scope, receive, secure_send)
                return
            if len(content_length) > 10 or int(content_length) > limit:
                await JSONResponse({"detail": limit_error}, status_code=413)(scope, receive, secure_send)
                return
        try:
            await self.app(scope, limited_receive, secure_send)
        except Exception as exc:
            if started:
                raise
            if scope.get("xasanchat.body_limit"):
                await JSONResponse({"detail": limit_error}, status_code=413)(scope, receive, secure_send)
                return
            logger.error("XasanChat HTTP xatosi: %s", type(exc).__name__)
            await JSONResponse({"detail": SERVER_ERROR}, status_code=500)(scope, receive, secure_send)
