"""ASGI ingress body caps and process-local upload concurrency control."""
import json
import os
from threading import BoundedSemaphore

from fastapi import HTTPException

from rate_limiting import enforce_rate_limit


DEFAULT_REQUEST_BODY_BYTES = 2 * 1024 * 1024
DEFAULT_UPLOAD_REQUEST_BODY_BYTES = 300_000_000 + 1024 * 1024
_UPLOAD_SLOTS = BoundedSemaphore(2)


def _positive_env(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw)
    except ValueError:
        raise RuntimeError(f"{name} must be a positive integer.") from None
    if value < 1:
        raise RuntimeError(f"{name} must be a positive integer.")
    return value


async def _reject(send, status: int, detail: str, headers: list[tuple[bytes, bytes]] = ()):
    body = json.dumps({"detail": detail}, separators=(",", ":")).encode("utf-8")
    await send({"type": "http.response.start", "status": status,
                "headers": list(headers) + [(b"content-type", b"application/json"),
                                             (b"content-length", str(len(body)).encode("ascii"))]})
    await send({"type": "http.response.body", "body": body, "more_body": False})


class RequestBodyLimitMiddleware:
    """Count actual ASGI request bytes, including chunked multipart bodies."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        is_upload = path == "/media/upload" and scope.get("method", "").upper() == "POST"
        try:
            limit = _positive_env(
                "MAX_UPLOAD_REQUEST_BODY_BYTES" if is_upload else "MAX_REQUEST_BODY_BYTES",
                DEFAULT_UPLOAD_REQUEST_BODY_BYTES if is_upload else DEFAULT_REQUEST_BODY_BYTES,
            )
        except RuntimeError:
            await _reject(send, 503, "Request size limits are not configured.")
            return

        lengths = [value for key, value in scope.get("headers", ()) if key.lower() == b"content-length"]
        if len(lengths) > 1:
            await _reject(send, 400, "Invalid Content-Length.")
            return
        if lengths:
            try:
                declared = int(lengths[0].decode("ascii"))
            except (UnicodeDecodeError, ValueError):
                await _reject(send, 400, "Invalid Content-Length.")
                return
            if declared < 0:
                await _reject(send, 400, "Invalid Content-Length.")
                return
            if declared > limit:
                await _reject(send, 413, "Request body exceeds the configured limit.")
                return

        upload_slot = False
        if is_upload:
            client = scope.get("client")
            identity = client[0] if client and client[0] else "unknown"
            try:
                enforce_rate_limit("upload_ingress", "ip:" + identity)
            except HTTPException as exc:
                await _reject(send, exc.status_code, str(exc.detail),
                              [(b"retry-after", exc.headers.get("Retry-After", "1").encode("ascii"))])
                return
            upload_slot = _UPLOAD_SLOTS.acquire(blocking=False)
            if not upload_slot:
                await _reject(send, 429, "Upload processing is temporarily busy.",
                              [(b"retry-after", b"1")])
                return

        total = 0
        oversized = False
        replacement_started = False
        replacement_body_sent = False

        async def limited_receive():
            nonlocal total, oversized
            if oversized:
                return {"type": "http.disconnect"}
            message = await receive()
            if message.get("type") == "http.request":
                total += len(message.get("body", b""))
                if total > limit:
                    oversized = True
                    return {"type": "http.disconnect"}
            return message

        async def limited_send(message):
            nonlocal replacement_started, replacement_body_sent
            if not oversized:
                await send(message)
                return
            if message.get("type") == "http.response.start" and not replacement_started:
                replacement_started = True
                body = b'{"detail":"Request body exceeds the configured limit."}'
                await send({"type": "http.response.start", "status": 413,
                            "headers": [(b"content-type", b"application/json"),
                                        (b"content-length", str(len(body)).encode("ascii"))]})
            elif message.get("type") == "http.response.body" and not replacement_body_sent:
                replacement_body_sent = True
                await send({"type": "http.response.body",
                            "body": b'{"detail":"Request body exceeds the configured limit."}',
                            "more_body": False})

        try:
            await self.app(scope, limited_receive, limited_send)
        except Exception:
            if not oversized:
                raise
            if not replacement_started:
                await _reject(send, 413, "Request body exceeds the configured limit.")
            elif not replacement_body_sent:
                await send({"type": "http.response.body",
                            "body": b'{"detail":"Request body exceeds the configured limit."}',
                            "more_body": False})
        finally:
            if upload_slot:
                _UPLOAD_SLOTS.release()
