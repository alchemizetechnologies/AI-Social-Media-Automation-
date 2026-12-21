import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import os
from threading import Barrier
import unittest
from unittest.mock import patch

from fastapi import HTTPException

import database
import facebook_oauth
import media_resource_limits
from rate_limiting import ProcessLocalRateLimiter
from request_security import RequestBodyLimitMiddleware


class SecurityHardeningTests(unittest.TestCase):
    def test_database_pool_defaults_and_bounds(self):
        with patch.dict(os.environ, {}, clear=True):
            options = database.database_pool_options()
        self.assertEqual(options, {
            "pool_size": 10, "max_overflow": 5, "pool_timeout": 30,
            "pool_recycle": 1800, "pool_pre_ping": True,
        })
        with patch.dict(os.environ, {"DB_MAX_OVERFLOW": "not-a-number"}, clear=True):
            with self.assertRaisesRegex(RuntimeError, "DB_MAX_OVERFLOW"):
                database.database_pool_options()
        with patch.dict(os.environ, {"DB_POOL_PRE_PING": "maybe"}, clear=True):
            with self.assertRaisesRegex(RuntimeError, "DB_POOL_PRE_PING"):
                database.database_pool_options()

    def test_rate_limits_are_identity_and_rule_scoped(self):
        limiter = ProcessLocalRateLimiter()
        with patch.dict(os.environ, {"RATE_LIMIT_PUBLISHING_MAX": "1"}):
            self.assertEqual(limiter.check("publishing", "user:a", now=10), (True, 0))
            self.assertFalse(limiter.check("publishing", "user:a", now=11)[0])
            self.assertEqual(limiter.check("publishing", "user:b", now=11), (True, 0))
            self.assertEqual(limiter.check("oauth", "user:a", now=11), (True, 0))

    def test_rate_limiter_serializes_concurrent_user_requests(self):
        limiter = ProcessLocalRateLimiter()
        barrier = Barrier(16)

        def request(_):
            barrier.wait()
            return limiter.check("publishing", "user:shared", now=10)[0]

        with patch.dict(os.environ, {"RATE_LIMIT_PUBLISHING_MAX": "4"}):
            with ThreadPoolExecutor(max_workers=16) as pool:
                outcomes = list(pool.map(request, range(16)))
        self.assertEqual(sum(outcomes), 4)

    def test_upload_processing_slot_is_bounded(self):
        with patch.dict(os.environ, {"MAX_CONCURRENT_MEDIA_INSPECTIONS": "1"}):
            media_resource_limits.reset_gates_for_tests()
            gate = media_resource_limits._inspection_gate
            self.assertTrue(gate.acquire(blocking=False))
            try:
                with self.assertRaises(HTTPException) as error:
                    with media_resource_limits.media_inspection_slot():
                        pass
                self.assertEqual(error.exception.status_code, 429)
            finally:
                gate.release()
        media_resource_limits.reset_gates_for_tests()

    def test_content_length_rejected_before_body_read(self):
        async def run():
            called = False

            async def app(scope, receive, send):
                nonlocal called
                called = True

            messages = []
            async def send(message):
                messages.append(message)

            async def receive():
                raise AssertionError("oversized declared body must not be read")

            middleware = RequestBodyLimitMiddleware(app)
            with patch.dict(os.environ, {"MAX_REQUEST_BODY_BYTES": "4"}):
                await middleware({"type": "http", "method": "POST", "path": "/x",
                                  "headers": [(b"content-length", b"5")]}, receive, send)
            return called, messages

        called, messages = asyncio.run(run())
        self.assertFalse(called)
        self.assertEqual(messages[0]["status"], 413)

    def test_streamed_multipart_body_is_counted(self):
        async def run():
            incoming = iter([
                {"type": "http.request", "body": b"abc", "more_body": True},
                {"type": "http.request", "body": b"def", "more_body": False},
            ])
            messages = []
            async def receive():
                return next(incoming)
            async def send(message):
                messages.append(message)
            async def app(scope, receive, send):
                while True:
                    message = await receive()
                    if message["type"] == "http.disconnect":
                        break
                    if not message.get("more_body"):
                        break
                await send({"type": "http.response.start", "status": 200, "headers": []})
                await send({"type": "http.response.body", "body": b"ok"})
            middleware = RequestBodyLimitMiddleware(app)
            with patch.dict(os.environ, {"MAX_REQUEST_BODY_BYTES": "4"}):
                await middleware({"type": "http", "method": "POST", "path": "/x",
                                  "headers": []}, receive, send)
            return messages

        messages = asyncio.run(run())
        self.assertEqual(messages[0]["status"], 413)
        self.assertEqual(json.loads(messages[1]["body"]), {
            "detail": "Request body exceeds the configured limit."
        })

    def test_facebook_oauth_response_is_bounded(self):
        class Response:
            def __init__(self):
                self.remaining = b" " * (facebook_oauth.MAX_FACEBOOK_OAUTH_RESPONSE_BYTES + 1)
            def read(self, size=-1):
                take = len(self.remaining) if size < 0 else size
                result, self.remaining = self.remaining[:take], self.remaining[take:]
                return result

        with self.assertRaises(facebook_oauth.FacebookOAuthError):
            facebook_oauth._read_json_response(Response())

    def test_oauth_url_redacts_sensitive_query_values(self):
        url = "https://graph.facebook.com/token?client_secret=hidden&code=private&grant_type=authorization_code"
        safe = facebook_oauth._redact_oauth_url_for_logging(url)
        self.assertNotIn("hidden", safe)
        self.assertNotIn("private", safe)
        self.assertIn("grant_type=authorization_code", safe)


if __name__ == "__main__":
    unittest.main()
