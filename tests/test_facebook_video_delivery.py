import asyncio
import hashlib
import logging
import os
import stat
import tempfile
import unittest
import warnings
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from starlette.requests import Request

import facebook_video_delivery as delivery
import main
from authentication import AuthenticatedUser
from database import Base
from models import (
    FacebookPageCredential,
    FacebookVideoJob,
    MediaAsset,
    Post,
    User,
)


OWNER_ID = "00000000-0000-4000-8000-000000000221"
OTHER_OWNER_ID = "00000000-0000-4000-8000-000000000222"
OWNER = AuthenticatedUser(
    user_id="delivery-owner",
    user_name="Delivery Owner",
    internal_user_id=OWNER_ID,
)
OTHER_OWNER = AuthenticatedUser(
    user_id="delivery-other-owner",
    user_name="Other Owner",
    internal_user_id=OTHER_OWNER_ID,
)
SIGNING_SECRET = "isolated-video-delivery-signing-secret-32"
SESSION_SECRET = "different-isolated-session-signing-secret"
MP4_CONTENT = (
    b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2"
    b"\x00\x00\x00\x1fmdatregistered-video-payload"
)


class FacebookVideoDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.media_directory = Path(self.temporary_directory.name) / "media"
        self.media_directory.mkdir()
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(self.engine)
        self.session = sessionmaker(bind=self.engine, expire_on_commit=False)()
        self.session.add_all((User(id=OWNER_ID), User(id=OTHER_OWNER_ID)))
        self.credential = FacebookPageCredential(
            internal_user_id=OWNER_ID,
            page_id="delivery-page",
            is_active=True,
            encrypted_access_token=b"isolated-test-token",
            encryption_key_version=1,
        )
        self.session.add(self.credential)
        self.session.flush()
        self.asset = self.add_asset(OWNER_ID, MP4_CONTENT)
        self.post = Post(
            owner_user_id=OWNER_ID,
            facebook_page_id="delivery-page",
            media_asset_id=self.asset.id,
            media_type="video",
            platform="facebook",
            status="pending",
        )
        self.session.add(self.post)
        self.session.flush()
        self.job = FacebookVideoJob(
            post_id=self.post.id,
            owner_user_id=OWNER_ID,
            facebook_page_id="delivery-page",
            media_asset_id=self.asset.id,
            platform="facebook",
            media_type="video",
            state="queued",
            phase="preflight",
        )
        self.session.add(self.job)
        self.session.commit()

        self.previous_db_override = main.app.dependency_overrides.get(main.get_db)
        self.previous_user_override = main.app.dependency_overrides.get(
            main.get_current_user
        )
        main.app.dependency_overrides[main.get_db] = lambda: self.session
        main.app.dependency_overrides[main.get_current_user] = lambda: self.user
        self.user = OWNER
        self.client = TestClient(main.app, base_url="https://testserver")
        self.environment = patch.dict(
            os.environ,
            {
                delivery.FACEBOOK_VIDEO_MEDIA_SIGNING_SECRET_ENV: SIGNING_SECRET,
                delivery.BACKEND_SESSION_SIGNING_SECRET_ENV: SESSION_SECRET,
                "MEDIA_STORAGE_DIR": str(self.media_directory),
                "PUBLIC_MEDIA_BASE_URL": "https://media.example",
                delivery.FACEBOOK_VIDEO_DELIVERY_MAX_SNAPSHOTS_ENV: "2",
            },
            clear=False,
        )
        self.environment.start()

    def tearDown(self):
        self.environment.stop()
        if self.previous_db_override is None:
            main.app.dependency_overrides.pop(main.get_db, None)
        else:
            main.app.dependency_overrides[main.get_db] = self.previous_db_override
        if self.previous_user_override is None:
            main.app.dependency_overrides.pop(main.get_current_user, None)
        else:
            main.app.dependency_overrides[main.get_current_user] = (
                self.previous_user_override
            )
        self.client.close()
        self.session.close()
        self.engine.dispose()
        self.temporary_directory.cleanup()

    def add_asset(self, owner_id, content):
        storage_key = "{}.mp4".format(uuid4().hex)
        (self.media_directory / storage_key).write_bytes(content)
        asset = MediaAsset(
            owner_user_id=owner_id,
            storage_key=storage_key,
            media_type="video",
            mime_type="video/mp4",
            file_size=len(content),
            sha256_hex=hashlib.sha256(content).hexdigest(),
        )
        self.session.add(asset)
        self.session.flush()
        return asset

    def make_delivery_url(self, *, now=None):
        return delivery.create_facebook_video_delivery_url(
            self.session,
            self.post.id,
            now=now,
        )

    def request_url(self, url, *, method="GET", headers=None):
        parsed = urlsplit(url)
        return self.client.request(
            method,
            parsed.path + ("?" + parsed.query if parsed.query else ""),
            headers=headers,
        )

    def mark_request_started(self):
        self.job.state = "processing"
        self.job.phase = "submitting"
        self.job.external_request_started_at = datetime.now(timezone.utc)
        self.session.commit()

    def test_valid_delivery_is_bound_to_committed_job_and_asset(self):
        url = self.make_delivery_url()
        self.assertEqual(self.request_url(url).status_code, 404)

        self.mark_request_started()
        parsed = urlsplit(url)
        response = self.client.get(parsed.path + "/?" + parsed.query)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, MP4_CONTENT)
        self.assertEqual(response.headers["content-type"], "video/mp4")
        self.assertEqual(response.headers["cache-control"], "private, no-store")

    def test_expired_and_tampered_capabilities_are_rejected(self):
        expired_url = self.make_delivery_url(
            now=datetime.now(timezone.utc)
            - timedelta(seconds=delivery.FACEBOOK_VIDEO_DELIVERY_TTL_SECONDS + 1)
        )
        self.mark_request_started()
        self.assertEqual(self.request_url(expired_url).status_code, 404)

        active_url = self.make_delivery_url()
        parsed = urlsplit(active_url)
        token = parse_qs(parsed.query)["cap"][0]
        encoded_payload, encoded_signature = token.split(".", 1)
        replacement = "A" if encoded_signature[0] != "A" else "B"
        tampered_token = "{}.{}{}".format(
            encoded_payload,
            replacement,
            encoded_signature[1:],
        )
        tampered_url = "{}?cap={}".format(
            parsed.path,
            tampered_token,
        )
        response = self.client.get(tampered_url)
        self.assertEqual(response.status_code, 404)

    def test_cross_owner_and_incorrect_job_binding_are_rejected(self):
        self.mark_request_started()
        self.user = OTHER_OWNER
        owner_preview = self.client.get(
            "/media/assets/{}/content".format(self.asset.id)
        )
        self.assertEqual(owner_preview.status_code, 404)

        self.user = OWNER
        token = delivery._create_capability_token(
            post_id=self.post.id,
            owner_user_id=OTHER_OWNER_ID,
            facebook_page_id="delivery-page",
            media_asset_id=self.asset.id,
            expires_at=int(datetime.now(timezone.utc).timestamp())
            + delivery.FACEBOOK_VIDEO_DELIVERY_TTL_SECONDS,
        )
        self.assertEqual(
            self.client.get(
                "{}?cap={}".format(delivery.FACEBOOK_VIDEO_DELIVERY_PATH, token)
            ).status_code,
            404,
        )

    def test_terminal_jobs_invalidate_delivery_capabilities(self):
        url = self.make_delivery_url()
        self.mark_request_started()

        terminal_states = ("failed", "reconciliation_required", "published")
        for state in terminal_states:
            with self.subTest(state=state):
                self.job.state = state
                if state == "published":
                    now = datetime.now(timezone.utc)
                    self.job.phase = "complete"
                    self.job.completed_at = now
                    self.job.meta_publish_verified_at = now
                    self.post.facebook_video_id = "published-video-id"
                else:
                    self.job.phase = "submitting"
                self.session.commit()
                self.assertEqual(self.request_url(url).status_code, 404)

                self.job.state = "processing"
                self.job.phase = "submitting"
                self.job.completed_at = None
                self.job.meta_publish_verified_at = None
                self.post.facebook_video_id = None
                self.session.commit()

        self.job.state = "cancelled"
        self.job.phase = "preflight"
        self.job.external_request_started_at = None
        self.session.commit()
        self.assertEqual(self.request_url(url).status_code, 404)

    def test_page_disconnect_and_expired_credentials_invalidate_capability(self):
        url = self.make_delivery_url()
        self.mark_request_started()

        self.credential.is_active = False
        self.credential.encrypted_access_token = None
        self.session.commit()
        self.assertEqual(self.request_url(url).status_code, 404)

        self.credential.is_active = True
        self.credential.encrypted_access_token = b"isolated-test-token"
        self.credential.token_expires_at = datetime.now(timezone.utc) - timedelta(
            seconds=1
        )
        self.session.commit()
        self.assertEqual(self.request_url(url).status_code, 404)

        wrong_page_token = delivery._create_capability_token(
            post_id=self.post.id,
            owner_user_id=OWNER_ID,
            facebook_page_id="different-page",
            media_asset_id=self.asset.id,
            expires_at=int(datetime.now(timezone.utc).timestamp())
            + delivery.FACEBOOK_VIDEO_DELIVERY_TTL_SECONDS,
        )
        self.assertEqual(
            self.client.get(
                "{}?cap={}".format(
                    delivery.FACEBOOK_VIDEO_DELIVERY_PATH,
                    wrong_page_token,
                )
            ).status_code,
            404,
        )

    def test_modified_file_fails_integrity_validation(self):
        changed_content = bytearray(MP4_CONTENT)
        changed_content[-1] ^= 0x01
        (self.media_directory / self.asset.storage_key).write_bytes(changed_content)
        self.mark_request_started()

        response = self.client.get(
            "/media/assets/{}/content".format(self.asset.id)
        )
        self.assertEqual(response.status_code, 404)
        self.assertNotIn("sha256", response.text.casefold())

    def test_owner_preview_requires_owner_authentication(self):
        own = self.client.get("/media/assets/{}/content".format(self.asset.id))
        self.assertEqual(own.status_code, 200)
        self.assertEqual(own.content, MP4_CONTENT)

        self.user = OTHER_OWNER
        foreign = self.client.get("/media/assets/{}/content".format(self.asset.id))
        self.assertEqual(foreign.status_code, 404)

        user_override = main.app.dependency_overrides.pop(
            main.get_current_user
        )
        try:
            unauthenticated = self.client.get(
                "/media/assets/{}/content".format(self.asset.id)
            )
        finally:
            main.app.dependency_overrides[main.get_current_user] = user_override
        self.assertEqual(unauthenticated.status_code, 401)

    def test_head_and_range_requests_use_verified_snapshot(self):
        head = self.client.head(
            "/media/assets/{}/content".format(self.asset.id)
        )
        self.assertEqual(head.status_code, 200)
        self.assertEqual(head.headers["content-length"], str(len(MP4_CONTENT)))
        self.assertEqual(head.content, b"")

        ranged = self.client.get(
            "/media/assets/{}/content".format(self.asset.id),
            headers={"Range": "bytes=4-11"},
        )
        self.assertEqual(ranged.status_code, 206)
        self.assertEqual(ranged.content, MP4_CONTENT[4:12])
        self.assertEqual(
            ranged.headers["content-range"],
            "bytes 4-11/{}".format(len(MP4_CONTENT)),
        )

        unsatisfiable = self.client.get(
            "/media/assets/{}/content".format(self.asset.id),
            headers={"Range": "bytes=999999-"},
        )
        self.assertEqual(unsatisfiable.status_code, 416)

    def test_owner_preview_openapi_has_distinct_get_and_head_operation_ids(self):
        previous_schema = main.app.openapi_schema
        main.app.openapi_schema = None
        try:
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                openapi = main.app.openapi()
        finally:
            main.app.openapi_schema = previous_schema

        operations = openapi["paths"][
            "/media/assets/{media_asset_id}/content"
        ]
        get_operation_id = operations["get"]["operationId"]
        head_operation_id = operations["head"]["operationId"]
        self.assertNotEqual(get_operation_id, head_operation_id)
        self.assertFalse(
            any("Duplicate Operation ID" in str(item.message) for item in caught)
        )

    def test_snapshot_capacity_is_bounded_and_released_after_file_errors(self):
        gate = delivery.VideoSnapshotCapacityGate()
        with patch.dict(
            os.environ,
            {delivery.FACEBOOK_VIDEO_DELIVERY_MAX_SNAPSHOTS_ENV: "1"},
            clear=False,
        ):
            lease = gate.acquire()
            with self.assertRaises(delivery.VideoSnapshotCapacityError):
                gate.acquire()
            self.assertEqual(gate.active_slots, 1)
            lease.release()
            lease.release()
            self.assertEqual(gate.active_slots, 0)

            with patch.object(
                delivery,
                "_open_verified_video_file",
                side_effect=delivery._PreflightError(
                    "test_failure",
                    "sanitized",
                    retryable=False,
                ),
            ):
                with self.assertRaises(delivery.FacebookVideoDeliveryFileError):
                    delivery.open_verified_video_snapshot(
                        self.asset,
                        capacity_gate=gate,
                    )
            self.assertEqual(gate.active_slots, 0)

            with patch.object(
                delivery.tempfile,
                "TemporaryFile",
                side_effect=OSError("isolated temporary storage failure"),
            ):
                with self.assertRaises(delivery.FacebookVideoDeliveryFileError):
                    delivery.open_verified_video_snapshot(
                        self.asset,
                        capacity_gate=gate,
                    )
            self.assertEqual(gate.active_slots, 0)

            invalid_gate = delivery.VideoSnapshotCapacityGate()
            with patch.dict(
                os.environ,
                {delivery.FACEBOOK_VIDEO_DELIVERY_MAX_SNAPSHOTS_ENV: "5"},
                clear=False,
            ):
                with self.assertRaises(
                    delivery.FacebookVideoDeliveryConfigurationError
                ):
                    invalid_gate.acquire()
            self.assertEqual(invalid_gate.active_slots, 0)

    def test_snapshot_capacity_rejection_is_http_429(self):
        with patch.object(
            main,
            "open_verified_video_snapshot",
            side_effect=delivery.VideoSnapshotCapacityError(),
        ):
            response = self.client.get(
                "/media/assets/{}/content".format(self.asset.id)
            )
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.headers["retry-after"], "1")

    def test_interrupted_stream_releases_snapshot_capacity(self):
        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.4"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "https",
            "path": "/media/assets/{}/content".format(self.asset.id),
            "raw_path": b"/",
            "query_string": b"",
            "headers": [],
            "server": ("testserver", 443),
            "client": ("testclient", 1234),
        }
        request = Request(scope)
        gate = delivery._VIDEO_SNAPSHOT_CAPACITY_GATE
        initial_active_slots = gate.active_slots
        snapshot_stream = tempfile.TemporaryFile(mode="w+b")
        with patch.object(
            delivery.tempfile,
            "TemporaryFile",
            return_value=snapshot_stream,
        ):
            response = main._verified_video_http_response(self.asset, request)
        self.assertEqual(gate.active_slots, initial_active_slots + 1)
        body_send_attempted = False

        async def receive():
            await asyncio.sleep(3600)

        async def send(message):
            nonlocal body_send_attempted
            if message["type"] == "http.response.body":
                body_send_attempted = True
                raise asyncio.CancelledError()

        with self.assertRaises(asyncio.CancelledError):
            asyncio.run(response(scope, receive, send))

        self.assertTrue(body_send_attempted)
        self.assertTrue(snapshot_stream.closed)
        self.assertEqual(gate.active_slots, initial_active_slots)

    def test_direct_public_video_is_denied_but_photo_delivery_is_preserved(self):
        image_key = "{}.jpg".format(uuid4().hex)
        image_content = b"\xff\xd8\xffphoto-content"
        (self.media_directory / image_key).write_bytes(image_content)
        legacy_jpeg_key = "legacy-photo-2019.JPG"
        legacy_jpeg_content = b"\xff\xd8\xfflegacy-jpeg"
        (self.media_directory / legacy_jpeg_key).write_bytes(
            legacy_jpeg_content
        )
        legacy_png_key = "2017.banner.png"
        legacy_png_content = b"\x89PNG\r\n\x1a\nlegacy-png"
        (self.media_directory / legacy_png_key).write_bytes(legacy_png_content)

        media_mount = next(
            route for route in main.app.routes if getattr(route, "name", None) == "uploaded-media"
        )
        previous_directories = media_mount.app.all_directories
        previous_directory = media_mount.app.directory
        media_mount.app.all_directories = [str(self.media_directory)]
        media_mount.app.directory = str(self.media_directory)
        try:
            video = self.client.get("/media/{}".format(self.asset.storage_key))
            image = self.client.get("/media/{}".format(image_key))
            image_head = self.client.head("/media/{}".format(image_key))
            legacy_jpeg = self.client.get(
                "/media/{}".format(legacy_jpeg_key)
            )
            legacy_png = self.client.get("/media/{}".format(legacy_png_key))
        finally:
            media_mount.app.all_directories = previous_directories
            media_mount.app.directory = previous_directory

        self.assertEqual(video.status_code, 404)
        self.assertEqual(image.status_code, 200)
        self.assertEqual(image.content, image_content)
        self.assertEqual(image_head.status_code, 200)
        self.assertEqual(image_head.content, b"")
        self.assertEqual(
            image_head.headers["content-length"],
            str(len(image_content)),
        )
        self.assertEqual(legacy_jpeg.status_code, 200)
        self.assertEqual(legacy_jpeg.content, legacy_jpeg_content)
        self.assertEqual(legacy_jpeg.headers["content-type"], "image/jpeg")
        self.assertEqual(legacy_png.status_code, 200)
        self.assertEqual(legacy_png.content, legacy_png_content)
        self.assertEqual(legacy_png.headers["content-type"], "image/png")

        blocked_paths = (
            "/media/{}".format(self.asset.storage_key.upper()),
            "/media/{}%2Emp4".format(self.asset.storage_key[:-4]),
            "/media/{}%2eMP4".format(self.asset.storage_key[:-4]),
            "/media/nested/{}".format(self.asset.storage_key),
            "/media/%2e%2e%2f{}".format(self.asset.storage_key),
        )
        for path in blocked_paths:
            with self.subTest(path=path):
                self.assertNotEqual(self.client.get(path).status_code, 200)

    def test_legacy_local_video_without_registered_asset_fails_closed(self):
        legacy_key = "legacy-video-record.mp4"
        legacy_path = "/media/{}".format(legacy_key)
        (self.media_directory / legacy_key).write_bytes(MP4_CONTENT)
        legacy_post = Post(
            owner_user_id=OWNER_ID,
            facebook_page_id="delivery-page",
            media_type="video",
            platform="facebook",
            status="pending",
            media_url=legacy_path,
        )
        self.session.add(legacy_post)
        self.session.commit()
        self.assertIsNone(legacy_post.media_asset_id)

        media_mount = next(
            route for route in main.app.routes if getattr(route, "name", None) == "uploaded-media"
        )
        previous_directories = media_mount.app.all_directories
        previous_directory = media_mount.app.directory
        media_mount.app.all_directories = [str(self.media_directory)]
        media_mount.app.directory = str(self.media_directory)
        try:
            public_response = self.client.get(legacy_path)
            owner_preview = self.client.get(
                "/media/assets/{}/content".format(uuid4())
            )
        finally:
            media_mount.app.all_directories = previous_directories
            media_mount.app.directory = previous_directory

        self.assertEqual(public_response.status_code, 404)
        self.assertEqual(owner_preview.status_code, 404)

    def test_public_static_route_rejects_symlink_alias_to_video(self):
        alias_key = "{}.jpg".format(uuid4().hex)
        alias_path = self.media_directory / alias_key
        mocked_symlink = False
        try:
            os.symlink(
                self.media_directory / self.asset.storage_key,
                alias_path,
            )
        except (NotImplementedError, OSError):
            mocked_symlink = True

        media_mount = next(
            route for route in main.app.routes if getattr(route, "name", None) == "uploaded-media"
        )
        previous_directories = media_mount.app.all_directories
        previous_directory = media_mount.app.directory
        media_mount.app.all_directories = [str(self.media_directory)]
        media_mount.app.directory = str(self.media_directory)
        try:
            if mocked_symlink:
                original_lstat = Path.lstat

                def lstat_with_video_symlink(path):
                    if path == alias_path:
                        return os.stat_result(
                            (
                                stat.S_IFLNK | 0o777,
                                0,
                                0,
                                0,
                                0,
                                0,
                                0,
                                0,
                                0,
                                0,
                            )
                        )
                    return original_lstat(path)

                with patch.object(
                    Path,
                    "lstat",
                    autospec=True,
                    side_effect=lstat_with_video_symlink,
                ):
                    response = self.client.get("/media/{}".format(alias_key))
            else:
                response = self.client.get("/media/{}".format(alias_key))
        finally:
            media_mount.app.all_directories = previous_directories
            media_mount.app.directory = previous_directory

        self.assertEqual(response.status_code, 404)

    def test_delivery_capability_is_removed_from_asgi_access_log_scope(self):
        seen_scope = {}

        async def inner_app(scope, _receive, _send):
            seen_scope.update(scope)

        middleware = delivery.FacebookVideoCapabilityLogRedactionMiddleware(
            inner_app
        )
        capability = "payload.signature"
        scope = {
            "type": "http",
            "method": "GET",
            "path": delivery.FACEBOOK_VIDEO_DELIVERY_PATH,
            "raw_path": (
                delivery.FACEBOOK_VIDEO_DELIVERY_PATH
                + "?cap="
                + capability
            ).encode("ascii"),
            "query_string": ("cap=" + capability).encode("ascii"),
            "headers": [],
        }

        asyncio.run(middleware(scope, lambda: None, lambda _message: None))

        self.assertEqual(seen_scope["query_string"], b"")
        self.assertEqual(
            seen_scope["raw_path"],
            delivery.FACEBOOK_VIDEO_DELIVERY_PATH.encode("ascii"),
        )
        self.assertEqual(
            seen_scope["state"]["facebook_video_capability"],
            capability,
        )

    def test_uvicorn_access_log_filter_removes_capability_query(self):
        capability = "do-not-log-this-capability"
        access_logger = logging.getLogger("uvicorn.access")
        with self.assertLogs(access_logger, level="INFO") as logs:
            access_logger.info(
                '%s - "%s %s HTTP/%s" %d',
                "127.0.0.1",
                "GET",
                "{}?cap={}".format(
                    delivery.FACEBOOK_VIDEO_DELIVERY_PATH,
                    capability,
                ),
                "1.1",
                404,
            )

        self.assertNotIn(capability, "\n".join(logs.output))
        self.assertIn(
            delivery.FACEBOOK_VIDEO_DELIVERY_PATH,
            "\n".join(logs.output),
        )
        self.assertNotIn("?", "\n".join(logs.output))

    def test_capability_is_absent_from_exception_responses_and_redirects(self):
        capability = "capability-exception-redaction-test"
        delivery_path = delivery.FACEBOOK_VIDEO_DELIVERY_PATH
        client = TestClient(
            main.app,
            base_url="https://testserver",
            raise_server_exceptions=False,
        )
        try:
            with patch.object(
                main,
                "resolve_facebook_video_delivery_asset",
                side_effect=RuntimeError("controlled resolver failure"),
            ):
                error_response = client.get(
                    "{}?cap={}".format(delivery_path, capability),
                    follow_redirects=False,
                )

            self.assertEqual(error_response.status_code, 500)
            self.assertNotIn(capability, error_response.text)
            self.assertNotIn(
                capability,
                error_response.headers.get("location", ""),
            )

            redirect_response = client.get(
                "{}/?cap={}".format(delivery_path, capability),
                follow_redirects=False,
            )
            self.assertEqual(redirect_response.status_code, 404)
            self.assertNotIn(
                capability,
                redirect_response.headers.get("location", ""),
            )
        finally:
            client.close()

    def test_signing_secret_must_be_distinct_from_session_secret(self):
        with patch.dict(
            os.environ,
            {
                delivery.FACEBOOK_VIDEO_MEDIA_SIGNING_SECRET_ENV: SESSION_SECRET,
                delivery.BACKEND_SESSION_SIGNING_SECRET_ENV: SESSION_SECRET,
            },
            clear=False,
        ):
            with self.assertRaises(
                delivery.FacebookVideoDeliveryConfigurationError
            ):
                self.make_delivery_url()


if __name__ == "__main__":
    unittest.main()
