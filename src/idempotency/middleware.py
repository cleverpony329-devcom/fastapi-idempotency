"""ASGI middleware for the Idempotency-Key header."""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Callable

from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .store import SQLiteStore

# Never replay these: cookies are secrets, and the server sets the others per response.
SKIP_HEADERS = {"set-cookie", "date", "content-length", "connection"}


def _hash(*parts: bytes) -> str:
    digest = hashlib.sha256()
    for part in parts:  # lengths keep ("ab", "c") different from ("a", "bc")
        digest.update(len(part).to_bytes(8) + part)
    return digest.hexdigest()


def by_credentials(headers: Headers) -> str:
    """Treat requests with the same Authorization and Cookie headers as one user."""
    return _hash(headers.get("authorization", "").encode(), headers.get("cookie", "").encode())


class IdempotencyMiddleware:
    def __init__(
        self,
        app: ASGIApp,
        store: SQLiteStore,
        methods: frozenset[str] = frozenset({"POST", "PATCH"}),
        max_body: int = 1_000_000,
        identify: Callable[[Headers], str] = by_credentials,
    ) -> None:
        self.app, self.store, self.methods = app, store, methods
        self.max_body, self.identify = max_body, identify

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] not in self.methods:
            return await self.app(scope, receive, send)
        headers = Headers(scope=scope)
        client_key = headers.get("idempotency-key")
        if client_key is None:
            return await self.app(scope, receive, send)

        async def reject(status: int, detail: str) -> None:
            await JSONResponse({"detail": detail}, status)(scope, receive, send)

        if not 1 <= len(client_key) <= 255:
            return await reject(400, "Idempotency-Key must have 1 to 255 characters")
        body = await self._read(receive)
        if body is None:
            return await reject(413, "Request body is too large for an idempotent request")

        # Including the user keeps people from seeing each other's responses.
        key = _hash(self.identify(headers).encode(), client_key.encode())
        fingerprint = _hash(
            scope["method"].encode(), scope["path"].encode(), scope["query_string"], body
        )
        token = uuid.uuid4().hex
        saved = await run_in_threadpool(self.store.begin, key, fingerprint, token)
        if saved is not None:
            if saved.fingerprint != fingerprint:
                return await reject(422, "This Idempotency-Key was used for a different request")
            if saved.status is None:
                return await reject(409, "The first request with this key is still running")
            replay = Response(saved.body, saved.status)
            for name, value in saved.headers:
                replay.headers.append(name, value)
            replay.headers["Idempotent-Replayed"] = "true"
            return await replay(scope, receive, send)

        await self._first(scope, receive, send, body, key, token)

    async def _read(self, receive: Receive) -> bytes | None:
        body = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return None
            body += message.get("body", b"")
            if len(body) > self.max_body:
                return None
            if not message.get("more_body"):
                return bytes(body)

    async def _first(
        self, scope: Scope, receive: Receive, send: Send, body: bytes, key: str, token: str
    ) -> None:
        sent_body, start, output, done = False, None, bytearray(), False

        async def replay_body() -> Message:
            nonlocal sent_body
            if sent_body:
                return await receive()
            sent_body = True
            return {"type": "http.request", "body": body, "more_body": False}

        async def capture(message: Message) -> None:
            nonlocal start, done
            if message["type"] == "http.response.start":
                start = message
            elif message["type"] == "http.response.body":
                output.extend(message.get("body", b""))
                if not message.get("more_body") and start["status"] < 500:
                    # Save before the client sees the end, so an immediate retry finds it.
                    kept = [
                        (name.decode("latin-1"), value.decode("latin-1"))
                        for name, value in start["headers"]
                        if name.decode("latin-1").lower() not in SKIP_HEADERS
                    ]
                    await run_in_threadpool(
                        self.store.finish, key, token, start["status"], kept, bytes(output)
                    )
                    done = True
            await send(message)

        try:
            await self.app(scope, replay_body, capture)
        finally:
            if not done:  # crashed or returned 5xx: allow a retry
                self.store.release(key, token)
