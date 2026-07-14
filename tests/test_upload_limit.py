from __future__ import annotations

import asyncio

from upload_limit import UploadBodyLimitMiddleware


def _scope(headers=()):
    return {
        "type": "http", "asgi": {"version": "3.0"}, "method": "POST",
        "path": "/upload", "raw_path": b"/upload", "query_string": b"",
        "headers": list(headers),
    }


async def _reader_app(_scope, receive, send):
    while True:
        message = await receive()
        if message["type"] == "http.disconnect":
            await send({"type": "http.response.start", "status": 499, "headers": []})
            await send({"type": "http.response.body", "body": b"disconnect"})
            return
        if not message.get("more_body", False):
            break
    await send({"type": "http.response.start", "status": 204, "headers": []})
    await send({"type": "http.response.body", "body": b""})


def test_chunked_body_is_rejected_at_threshold_without_consuming_remaining_stream():
    consumed = 0
    messages = [
        {"type": "http.request", "body": b"12345678", "more_body": True},
        {"type": "http.request", "body": b"abcdefgh", "more_body": True},
        {"type": "http.request", "body": b"X" * 10_000_000, "more_body": False},
    ]
    sent = []

    async def receive():
        nonlocal consumed
        message = messages[consumed]
        consumed += 1
        return message

    async def send(message):
        sent.append(message)

    middleware = UploadBodyLimitMiddleware(
        _reader_app, max_file_bytes=10, overhead_bytes=2, paths={"/upload"}
    )
    asyncio.run(middleware(_scope(), receive, send))
    assert consumed == 2
    assert sent[0]["status"] == 413


def test_content_length_is_rejected_before_receive():
    receive_called = False
    sent = []

    async def receive():
        nonlocal receive_called
        receive_called = True
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    middleware = UploadBodyLimitMiddleware(
        _reader_app, max_file_bytes=10, overhead_bytes=2, paths={"/upload"}
    )
    asyncio.run(middleware(_scope([(b"content-length", b"13")]), receive, send))
    assert not receive_called
    assert sent[0]["status"] == 413


def test_normal_body_and_disconnect_are_forwarded_without_500():
    async def run(message):
        sent = []

        async def receive():
            return message

        async def send(response):
            sent.append(response)

        middleware = UploadBodyLimitMiddleware(
            _reader_app, max_file_bytes=10, overhead_bytes=2, paths={"/upload"}
        )
        await middleware(_scope(), receive, send)
        return sent

    normal = asyncio.run(run({"type": "http.request", "body": b"ok", "more_body": False}))
    disconnected = asyncio.run(run({"type": "http.disconnect"}))
    assert normal[0]["status"] == 204
    assert disconnected[0]["status"] == 499
