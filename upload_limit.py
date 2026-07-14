"""Pure ASGI upload-body limit applied before multipart parsing/spooling."""
from __future__ import annotations

import json
from typing import Iterable


class UploadBodyTooLarge(Exception):
    pass


class UploadBodyLimitMiddleware:
    """Bound request bytes without buffering or consuming the remaining stream."""

    def __init__(self, app, *, max_file_bytes: int, overhead_bytes: int = 1024 * 1024,
                 paths: Iterable[str] = ()) -> None:
        self.app = app
        self.limit = max(0, int(max_file_bytes)) + max(0, int(overhead_bytes))
        self.paths = frozenset(paths)

    async def __call__(self, scope, receive, send):
        if (
            scope.get("type") != "http"
            or scope.get("method", "").upper() != "POST"
            or scope.get("path") not in self.paths
        ):
            await self.app(scope, receive, send)
            return

        headers = {key.lower(): value for key, value in scope.get("headers", ())}
        raw_length = headers.get(b"content-length")
        if raw_length is not None:
            try:
                if int(raw_length) > self.limit:
                    await self._reject(send)
                    return
            except (TypeError, ValueError):
                # Malformed Content-Length is handled by the HTTP server/parser.
                pass

        seen = 0
        exceeded = False
        response_started = False

        async def limited_receive():
            nonlocal seen, exceeded
            if exceeded:
                raise UploadBodyTooLarge
            message = await receive()
            if message.get("type") == "http.request":
                seen += len(message.get("body", b""))
                if seen > self.limit:
                    exceeded = True
                    raise UploadBodyTooLarge
            return message

        async def guarded_send(message):
            nonlocal response_started
            if exceeded:
                return
            if message.get("type") == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, guarded_send)
        except UploadBodyTooLarge:
            exceeded = True
        if exceeded:
            if not response_started:
                await self._reject(send)
            else:
                # An unusual ASGI app started its response before consuming the
                # request body. Never emit a second response-start frame.
                await send({"type": "http.response.body", "body": b"", "more_body": False})

    @staticmethod
    async def _reject(send) -> None:
        body = json.dumps({"detail": "上传请求体超过允许上限"}, ensure_ascii=False).encode()
        await send({
            "type": "http.response.start", "status": 413,
            "headers": [(b"content-type", b"application/json; charset=utf-8"),
                      (b"content-length", str(len(body)).encode())],
        })
        await send({"type": "http.response.body", "body": body})


__all__ = ["UploadBodyLimitMiddleware", "UploadBodyTooLarge"]
