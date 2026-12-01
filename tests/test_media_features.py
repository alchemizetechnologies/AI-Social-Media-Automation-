import os
import tempfile
import time
import unittest
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import HTTPException, UploadFile
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from starlette.datastructures import Headers
from starlette.requests import Request

import authentication
import facebook_publishing
import instagram_publishing
import main
import media_storage
from authentication import AuthenticatedUser
from database import Base
from facebook_publishing import publish_page_video
from instagram_publishing import (
    InstagramInputError,
    create_video_container,
    validate_public_image_url,
    validate_public_video_url,
)
from models import FacebookPageCredential, Post
from schma import PostCreate


USER = AuthenticatedUser(
    user_id="subject-1",
    user_name="Verified User",
    internal_user_id="00000000-0000-4000-8000-000000000001",
)


class FakeResponse:
    status = 200

    def __init__(self, payload):
        import json

        self.payload = json.dumps(payload).encode("utf-8")

    def read(self):
        return self.payload

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class AuthenticationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.private_key = rsa.generate_private_key(
            public_exponent=65537,
            key_size=2048,
        )
        cls.public_key = cls.private_key.public_key()

    def make_credentials(self, **claim_overrides):
        claims = {
            "iss": "https://identity.example",
            "aud": "socialmedia-api",
            "sub": "subject-1",
            "name": "Verified User",
            "exp": int(time.time()) + 60,
        }
        claims.update(claim_overrides)
        token = jwt.encode(claims, self.private_key, algorithm="RS256")
        return HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)

    def make_request(self):
        return Request(
            {
                "type": "http",
                "method": "GET",
                "headers": [],
                "query_string": b"",
            }
        )

    def test_missing_credentials_returns_401_when_oidc_settings_are_missing(self):
        with patch.dict(
            os.environ,
            {"OIDC_ISSUER": "", "OIDC_AUDIENCE": ""},
            clear=False,
        ):
            with self.assertRaises(HTTPException) as raised:
                authentication.get_current_user(self.make_request(), None)

        self.assertEqual(raised.exception.status_code, 401)
        self.assertEqual(raised.exception.detail, "Authentication required.")

    def test_identity_comes_from_verified_token_claims(self):
        credentials = self.make_credentials()
        client = SimpleNamespace(
            get_signing_key_from_jwt=lambda _token: SimpleNamespace(
                key=self.public_key
            )
        )
        with (
            patch.dict(
                os.environ,
                {
                    "OIDC_ISSUER": "https://identity.example",
                    "OIDC_AUDIENCE": "socialmedia-api",
                    "OIDC_NAME_CLAIM": "name",
                },
                clear=False,
            ),
            patch.object(authentication, "_jwks_client", return_value=client),
            patch.object(
                authentication,
                "resolve_internal_user_id",
                return_value=USER.internal_user_id,
            ),
        ):
            user = authentication.get_current_user(
                self.make_request(),
                credentials,
            )

        self.assertEqual(user, USER)

    def test_wrong_audience_and_missing_name_are_rejected(self):
        client = SimpleNamespace(
            get_signing_key_from_jwt=lambda _token: SimpleNamespace(
                key=self.public_key
            )
        )
        with (
            patch.dict(
                os.environ,
                {
                    "OIDC_ISSUER": "https://identity.example",
                    "OIDC_AUDIENCE": "socialmedia-api",
                    "OIDC_NAME_CLAIM": "name",
                },
                clear=False,
            ),
            patch.object(authentication, "_jwks_client", return_value=client),
        ):
            with self.assertRaises(HTTPException) as wrong_audience:
                authentication.get_current_user(
                    self.make_request(),
                    self.make_credentials(aud="other-api")
                )
            with self.assertRaises(HTTPException) as missing_name:
                authentication.get_current_user(
                    self.make_request(),
                    self.make_credentials(name="")
                )

        self.assertEqual(wrong_audience.exception.status_code, 401)
        self.assertEqual(missing_name.exception.status_code, 401)


class MediaUploadTests(unittest.TestCase):
    def upload(self, content: bytes, filename: str, content_type: str):
        return UploadFile(
            filename=filename,
            file=BytesIO(content),
            headers=Headers({"content-type": content_type}),
        )

    def test_jpeg_and_mp4_uploads_use_random_public_urls(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch.dict(
                os.environ,
                {
                    "MEDIA_STORAGE_DIR": directory,
                    "PUBLIC_MEDIA_BASE_URL": "https://media.example",
                },
                clear=False,
            ):
                image = media_storage.save_uploaded_media(
                    self.upload(b"\xff\xd8\xffjpeg-data", "my-photo.jpg", "image/jpeg"),
                    "image",
                )
                video = media_storage.save_uploaded_media(
                    self.upload(
                        b"\x00\x00\x00\x18ftypisomvideo-data",
                        "my-video.mp4",
                        "video/mp4",
                    ),
                    "video",
                )
                duplicate_video = media_storage.save_uploaded_media(
                    self.upload(
                        b"\x00\x00\x00\x18ftypisomvideo-data",
                        "my-video.mp4",
                        "video/mp4",
                    ),
                    "video",
                )

            self.assertEqual(image["media_type"], "image")
            self.assertTrue(str(image["media_url"]).startswith("https://media.example/media/"))
            self.assertTrue(str(image["filename"]).endswith(".jpg"))
            self.assertEqual(video["media_type"], "video")
            self.assertTrue(str(video["filename"]).endswith(".mp4"))
            self.assertTrue(str(video["media_url"]).endswith(".mp4"))
            self.assertEqual(len(list(Path(directory).glob("*.jpg"))), 1)
            self.assertNotEqual(video["filename"], duplicate_video["filename"])
            self.assertEqual(len(list(Path(directory).glob("*.mp4"))), 2)

    def test_upload_api_returns_success_filename_and_public_media_url(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch.dict(
                os.environ,
                {
                    "MEDIA_STORAGE_DIR": directory,
                    "PUBLIC_MEDIA_BASE_URL": "https://media.example",
                },
                clear=False,
            ):
                response = main.upload_media(
                    self.upload(
                        b"\x00\x00\x00\x18ftypisomvideo-data",
                        "my-video.mp4",
                        "video/mp4",
                    ),
                    media_type="video",
                    current_user=USER,
                )

        self.assertTrue(response["success"])
        self.assertEqual(response["media_type"], "video")
        self.assertTrue(response["filename"].endswith(".mp4"))
        self.assertTrue(
            response["media_url"].startswith("https://media.example/media/")
        )

    def test_upload_rejects_mime_mismatch_invalid_type_and_over_limit(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch.dict(
                os.environ,
                {
                    "MEDIA_STORAGE_DIR": directory,
                    "PUBLIC_MEDIA_BASE_URL": "https://media.example",
                },
                clear=False,
            ):
                with self.assertRaises(media_storage.MediaUploadError):
                    media_storage.save_uploaded_media(
                        self.upload(b"\xff\xd8\xffdata", "x.jpg", "image/png"),
                        "image",
                    )

                invalid_mp4_uploads = (
                    (
                        b"\x00\x00\x00\x18ftypisomvideo-data",
                        "video.jpg",
                        "video/mp4",
                    ),
                    (
                        b"\x00\x00\x00\x18ftypisomvideo-data",
                        "video.mp4",
                        "video/quicktime",
                    ),
                    (b"not-an-mp4", "video.mp4", "video/mp4"),
                )
                for content, filename, content_type in invalid_mp4_uploads:
                    with self.subTest(filename=filename, content_type=content_type):
                        with self.assertRaises(media_storage.MediaUploadError):
                            media_storage.save_uploaded_media(
                                self.upload(content, filename, content_type),
                                "video",
                            )

                with patch.object(media_storage, "MAX_IMAGE_BYTES", 4):
                    with self.assertRaises(media_storage.MediaUploadError):
                        media_storage.save_uploaded_media(
                            self.upload(
                                b"\xff\xd8\xffmore-than-limit",
                                "x.jpg",
                                "image/jpeg",
                            ),
                            "image",
                        )

                with self.assertRaises(media_storage.MediaUploadError):
                    media_storage.save_uploaded_media(
                        self.upload(b"not-media", "x.bin", "application/octet-stream"),
                        None,
                    )

            self.assertEqual(list(Path(directory).iterdir()), [])

    def test_video_and_reel_size_limits_are_distinct(self):
        with tempfile.TemporaryDirectory() as directory:
            with (
                patch.dict(
                    os.environ,
                    {
                        "MEDIA_STORAGE_DIR": directory,
                        "PUBLIC_MEDIA_BASE_URL": "https://media.example",
                    },
                    clear=False,
                ),
                patch.object(media_storage, "MAX_VIDEO_BYTES", 4),
                patch.object(media_storage, "MAX_REEL_BYTES", 20),
            ):
                video = self.upload(
                    b"\x00\x00\x00\x18ftypisom",
                    "x.mp4",
                    "video/mp4",
                )
                with self.assertRaises(media_storage.MediaUploadError):
                    media_storage.save_uploaded_media(video, "video")

                reel = media_storage.save_uploaded_media(
                    self.upload(
                        b"\x00\x00\x00\x18ftypisom",
                        "x.mp4",
                        "video/mp4",
                    ),
                    "reel",
                )
                self.assertEqual(reel["media_type"], "reel")

    def test_upload_requires_public_https_base_url(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch.dict(
                os.environ,
                {
                    "MEDIA_STORAGE_DIR": directory,
                    "PUBLIC_MEDIA_BASE_URL": "http://localhost:8000",
                },
                clear=False,
            ):
                with self.assertRaises(
                    media_storage.MediaStorageConfigurationError
                ):
                    media_storage.save_uploaded_media(
                        self.upload(b"\xff\xd8\xffdata", "x.jpg", "image/jpeg"),
                        "image",
                    )

            self.assertEqual(list(Path(directory).iterdir()), [])


class PostIdentityAndHistoryTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(self.engine)
        self.session = sessionmaker(bind=self.engine)()

    def tearDown(self):
        self.session.close()
        self.engine.dispose()

    def test_orm_default_and_response_keep_unverified_media_unknown(self):
        post = Post(
            user_id=USER.user_id,
            owner_user_id=USER.internal_user_id,
            user_name=USER.user_name,
            caption="legacy post",
            image_url="https://cdn.example.com/legacy",
            platform="instagram",
            status="pending",
        )
        self.session.add(post)
        self.session.commit()

        self.assertEqual(post.media_type, "unknown")
        self.assertEqual(main._post_response(post)["media_type"], "unknown")

    def test_create_saves_verified_identity_and_utc_timestamps(self):
        request = PostCreate(
            caption="identity test",
            platform="instagram",
            media_type="image",
            media_url="https://cdn.example.com/image.jpg",
        )
        with patch.object(main, "validate_public_image_url"):
            result = main.create_post(request, db=self.session, current_user=USER)

        post = self.session.get(Post, result["post_id"])
        self.assertEqual(post.user_id, "subject-1")
        self.assertEqual(post.user_name, "Verified User")
        self.assertEqual(post.instagram_status, "pending")
        self.assertEqual(post.facebook_status, "pending")
        self.assertTrue(main._utc_isoformat(post.created_at).endswith("+00:00"))
        self.assertTrue(result["created_at"].endswith("+00:00"))
        self.assertNotIn("user_id", request.model_dump())
        self.assertNotIn("user_name", request.model_dump())
        self.assertEqual(post.owner_user_id, USER.internal_user_id)

    def test_client_cannot_supply_identity_and_other_users_cannot_read_posts(self):
        with self.assertRaises(ValueError):
            PostCreate(
                caption="spoof",
                platform="instagram",
                media_type="image",
                image_url="https://cdn.example.com/image.jpg",
                user_id="victim",
                user_name="Victim",
                owner_user_id="00000000-0000-4000-8000-000000000099",
            )

        with self.assertRaises(ValueError):
            PostCreate(
                caption="missing media type",
                platform="instagram",
                media_url="https://cdn.example.com/image.jpg",
            )

        post = Post(
            user_id="another-subject",
            owner_user_id="00000000-0000-4000-8000-000000000002",
            user_name="Other Person",
            caption="private",
            image_url="https://cdn.example.com/image.jpg",
            media_url="https://cdn.example.com/image.jpg",
            media_type="image",
            platform="instagram",
            status="pending",
        )
        self.session.add(post)
        self.session.commit()
        with self.assertRaises(HTTPException) as raised:
            main.get_post_by_id(post.id, db=self.session, current_user=USER)
        self.assertEqual(raised.exception.status_code, 404)

    def test_legacy_unowned_posts_are_hidden_from_history_and_detail(self):
        legacy_post = Post(
            user_id=USER.user_id,
            owner_user_id=None,
            user_name=USER.user_name,
            caption="legacy unowned",
            image_url="https://cdn.example.com/legacy.jpg",
            media_type="unknown",
            platform="instagram",
            status="published",
        )
        self.session.add(legacy_post)
        self.session.commit()

        history = main.get_post_history(
            page=1,
            page_size=20,
            db=self.session,
            current_user=USER,
        )
        self.assertEqual(history["total"], 0)
        with self.assertRaises(HTTPException) as raised:
            main.get_post_by_id(
                legacy_post.id,
                db=self.session,
                current_user=USER,
            )
        self.assertEqual(raised.exception.status_code, 404)

    def test_history_is_user_scoped_and_paginated(self):
        for caption in ("first", "second", "third"):
            self.session.add(
                Post(
                    user_id=USER.user_id,
                    owner_user_id=USER.internal_user_id,
                    user_name=USER.user_name,
                    caption=caption,
                    image_url="https://cdn.example.com/image.jpg",
                    media_url="https://cdn.example.com/image.jpg",
                    media_type="image",
                    platform="instagram",
                    status="pending",
                )
            )
        self.session.add(
            Post(
                user_id="other",
                owner_user_id="00000000-0000-4000-8000-000000000002",
                user_name="Other User",
                caption="not visible",
                image_url="https://cdn.example.com/image.jpg",
                media_url="https://cdn.example.com/image.jpg",
                media_type="image",
                platform="instagram",
                status="pending",
            )
        )
        self.session.commit()

        result = main.get_post_history(
            page=2,
            page_size=1,
            db=self.session,
            current_user=USER,
        )
        self.assertEqual(result["total"], 3)
        self.assertEqual(result["page"], 2)
        self.assertEqual(len(result["items"]), 1)
        user_posts = main.get_posts_by_user(
            USER.user_id,
            page=1,
            page_size=100,
            db=self.session,
            current_user=USER,
        )
        self.assertEqual(user_posts["total"], 3)
        with self.assertRaises(HTTPException) as other_user:
            main.get_posts_by_user(
                "other",
                page=1,
                page_size=20,
                db=self.session,
                current_user=USER,
            )
        self.assertEqual(other_user.exception.status_code, 404)

    def test_history_uses_internal_owner_not_external_provider_subject(self):
        linked_identity_post = Post(
            user_id="facebook:app:subject",
            owner_user_id=USER.internal_user_id,
            user_name="Verified User",
            caption="same internal owner",
            image_url="https://cdn.example.com/linked.jpg",
            media_url="https://cdn.example.com/linked.jpg",
            media_type="image",
            platform="instagram",
            status="pending",
        )
        self.session.add(linked_identity_post)
        self.session.commit()

        result = main.get_post_history(
            page=1,
            page_size=20,
            db=self.session,
            current_user=USER,
        )
        self.assertEqual(result["total"], 1)
        self.assertEqual(result["items"][0]["caption"], "same internal owner")


class VideoPublishingTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(self.engine)
        self.session = sessionmaker(bind=self.engine)()
        self.session.add(
            FacebookPageCredential(
                internal_user_id=USER.internal_user_id,
                page_id="page-id",
                is_active=True,
                encrypted_access_token=b"encrypted-test-token",
                encryption_key_version=1,
            )
        )
        self.session.commit()

    def tearDown(self):
        self.session.close()
        self.engine.dispose()

    def create_post(self, platform="instagram", media_type="image", status="pending"):
        is_video = media_type in {"video", "reel"}
        media_url = (
            "https://cdn.example.com/video.mp4"
            if is_video
            else "https://cdn.example.com/image.jpg"
        )
        post = Post(
            user_id=USER.user_id,
            owner_user_id=USER.internal_user_id,
            user_name=USER.user_name,
            caption="video caption",
            image_url=None if is_video else media_url,
            media_url=media_url,
            media_type=media_type,
            platform=platform,
            status=status,
            facebook_page_id="page-id",
            instagram_status="pending" if platform == "instagram" else None,
            facebook_status="pending",
        )
        self.session.add(post)
        self.session.commit()
        return post

    def test_instagram_video_container_uses_video_or_reels_parameters(self):
        for requested_type, graph_type in (("video", "VIDEO"), ("reel", "REELS")):
            with patch(
                "instagram_publishing.urlopen",
                return_value=FakeResponse({"id": "container-id"}),
            ) as urlopen_mock:
                container_id = create_video_container(
                    "private-token",
                    "ig-user",
                    "https://cdn.example.com/video.mp4",
                    "caption",
                    requested_type,
                    "v27.0",
                )

            request = urlopen_mock.call_args.args[0]
            body = parse_qs(request.data.decode("utf-8"))
            self.assertEqual(container_id, "container-id")
            self.assertEqual(body["media_type"], [graph_type])
            self.assertEqual(body["video_url"], ["https://cdn.example.com/video.mp4"])
            self.assertNotIn("private-token", request.full_url)
            if requested_type == "reel":
                self.assertEqual(body["share_to_feed"], ["true"])

    def test_facebook_video_uses_versioned_video_host_and_file_url(self):
        with patch(
            "facebook_publishing.urlopen",
            return_value=FakeResponse({"id": "page-video-id"}),
        ) as urlopen_mock:
            video_id = publish_page_video(
                "private-token",
                "page-id",
                "https://cdn.example.com/video.mp4",
                "caption",
                "v27.0",
            )

        request = urlopen_mock.call_args.args[0]
        self.assertEqual(video_id, "page-video-id")
        self.assertEqual(
            request.full_url,
            "https://graph-video.facebook.com/v27.0/page-id/videos",
        )
        self.assertEqual(
            parse_qs(request.data.decode("utf-8")),
            {
                "file_url": ["https://cdn.example.com/video.mp4"],
                "description": ["caption"],
                "published": ["true"],
            },
        )
        self.assertNotIn("private-token", request.full_url)

    def test_instagram_video_and_reel_publishing_are_disabled_before_claim(self):
        for media_type in ("video", "reel"):
            with self.subTest(media_type=media_type):
                post = self.create_post(media_type=media_type)
                with (
                    patch.object(
                        main,
                        "get_instagram_publish_api_key",
                        return_value="publish-key",
                    ),
                    patch.object(main, "get_instagram_credentials") as credentials,
                    patch.object(main, "create_image_container") as create_image,
                    patch.object(main, "publish_container") as publish,
                ):
                    with self.assertRaises(HTTPException) as raised:
                        main.publish_instagram_post(
                            post.id,
                            self.session,
                            x_instagram_publish_key="publish-key",
                            current_user=USER,
                        )

                self.session.refresh(post)
                self.assertEqual(raised.exception.status_code, 501)
                self.assertEqual(post.status, "pending")
                self.assertIsNone(post.instagram_publish_started_at)
                self.assertIsNone(post.instagram_container_id)
                credentials.assert_not_called()
                create_image.assert_not_called()
                publish.assert_not_called()

    def test_unknown_media_type_blocks_instagram_resume_before_claim(self):
        post = self.create_post(media_type="unknown", status="failed")
        post.instagram_container_id = "saved-container"
        self.session.commit()

        with (
            patch.object(
                main,
                "get_instagram_publish_api_key",
                return_value="publish-key",
            ),
            patch.object(main, "get_instagram_credentials") as credentials,
            patch.object(main, "wait_for_container") as wait,
            patch.object(main, "publish_container") as publish,
        ):
            with self.assertRaises(HTTPException) as raised:
                main.publish_instagram_post(
                    post.id,
                    self.session,
                    x_instagram_publish_key="publish-key",
                    current_user=USER,
                )

        self.session.refresh(post)
        self.assertEqual(raised.exception.status_code, 409)
        self.assertEqual(post.status, "failed")
        self.assertEqual(post.instagram_container_id, "saved-container")
        self.assertIsNone(post.instagram_publish_started_at)
        credentials.assert_not_called()
        wait.assert_not_called()
        publish.assert_not_called()

    def test_unknown_and_video_crossposts_are_blocked_without_state_change(self):
        for media_type in ("unknown", "video", "reel"):
            with self.subTest(media_type=media_type):
                post = self.create_post(media_type=media_type, status="published")
                post.instagram_media_id = "ig-media-id"
                post.instagram_status = "published"
                self.session.commit()

                with (
                    patch.object(
                        main,
                        "_get_facebook_credentials_for_post",
                    ) as credentials,
                    patch.object(main, "publish_page_photo") as publish,
                ):
                    result = main._cross_post_to_facebook(self.session, post)

                self.session.refresh(post)
                self.assertEqual(result["status"], "not_attempted")
                self.assertIsNone(post.facebook_publish_started_at)
                self.assertIsNone(post.facebook_post_id)
                self.assertEqual(post.facebook_status, "pending")
                credentials.assert_not_called()
                publish.assert_not_called()

    def test_publish_is_rejected_for_a_different_authenticated_owner(self):
        post = self.create_post()
        post.owner_user_id = "00000000-0000-4000-8000-000000000099"
        self.session.commit()
        with (
            patch.object(main, "get_instagram_publish_api_key", return_value="publish-key"),
            patch.object(main, "get_instagram_credentials") as credentials,
        ):
            with self.assertRaises(HTTPException) as raised:
                main.publish_instagram_post(
                    post.id,
                    self.session,
                    x_instagram_publish_key="publish-key",
                    current_user=USER,
                )

        self.assertEqual(raised.exception.status_code, 404)
        credentials.assert_not_called()

    def test_facebook_publish_and_retry_reject_a_different_internal_owner(self):
        facebook_post = self.create_post(platform="facebook")
        facebook_post.owner_user_id = "00000000-0000-4000-8000-000000000099"
        instagram_post = self.create_post(status="published")
        instagram_post.instagram_media_id = "already-published-media"
        instagram_post.owner_user_id = "00000000-0000-4000-8000-000000000099"
        self.session.commit()

        with (
            patch.object(main, "get_facebook_publish_api_key", return_value="publish-key"),
            patch.object(main, "get_facebook_page_access_token") as credentials,
        ):
            with self.assertRaises(HTTPException) as publish_error:
                main.publish_facebook_post(
                    facebook_post.id,
                    db=self.session,
                    x_facebook_publish_key="publish-key",
                    current_user=USER,
                )
            with self.assertRaises(HTTPException) as retry_error:
                main.retry_facebook_post(
                    instagram_post.id,
                    db=self.session,
                    x_facebook_publish_key="publish-key",
                    current_user=USER,
                )

        self.assertEqual(publish_error.exception.status_code, 404)
        self.assertEqual(retry_error.exception.status_code, 404)
        credentials.assert_not_called()

    def test_definite_preflight_facebook_failure_can_retry_without_ig_republish(self):
        post = self.create_post(status="published", media_type="image")
        post.instagram_media_id = "ig-media-id"
        post.instagram_status = "published"
        post.facebook_status = "failed"
        self.session.commit()

        with (
            patch.object(main, "get_facebook_publish_api_key", return_value="publish-key"),
            patch.object(
                main,
                "get_facebook_page_access_token",
                return_value="page-token",
            ) as page_token_lookup,
            patch.object(main, "get_facebook_graph_api_version", return_value="v27.0"),
            patch.object(main, "validate_facebook_image_url"),
            patch.object(
                main,
                "publish_page_photo",
                return_value="page-photo-id",
            ) as publish_photo,
            patch.object(
                main,
                "get_facebook_permalink",
                return_value="https://facebook.example/photo",
            ),
        ):
            result = main.retry_facebook_post(
                post.id,
                self.session,
                x_facebook_publish_key="publish-key",
                current_user=USER,
            )

        self.session.refresh(post)
        self.assertEqual(result["facebook_post_id"], "page-photo-id")
        self.assertFalse(result["instagram_republished"])
        self.assertEqual(post.facebook_status, "published")
        publish_photo.assert_called_once()
        self.assertEqual(page_token_lookup.call_count, 2)
        page_token_lookup.assert_called_with(
            self.session, post.owner_user_id, "page-id"
        )

    def test_owner_page_token_is_used_for_instagram_crosspost(self):
        post = self.create_post(status="published")
        post.instagram_media_id = "ig-media-id"
        self.session.commit()

        with (
            patch.object(
                main,
                "get_facebook_page_access_token",
                return_value="crosspost-owner-token",
            ) as page_token_lookup,
            patch.object(main, "get_facebook_graph_api_version", return_value="v27.0"),
            patch.object(main, "validate_facebook_image_url"),
            patch.object(
                main,
                "publish_page_photo",
                return_value="page-photo-id",
            ) as publish_photo,
            patch.object(
                main,
                "get_facebook_permalink",
                return_value="https://facebook.example/photo",
            ),
        ):
            result = main._cross_post_to_facebook(self.session, post)

        self.assertEqual(result["status"], "published")
        self.assertEqual(page_token_lookup.call_count, 2)
        page_token_lookup.assert_called_with(
            self.session, post.owner_user_id, "page-id"
        )
        self.assertEqual(
            publish_photo.call_args.args[0],
            "crosspost-owner-token",
        )

    def test_missing_owner_page_token_blocks_crosspost_and_retry(self):
        crosspost = self.create_post(status="published")
        crosspost.instagram_media_id = "ig-crosspost-media"
        retry = self.create_post(status="published")
        retry.instagram_media_id = "ig-retry-media"
        retry.facebook_status = "failed"
        self.session.commit()

        with (
            patch.object(main, "get_facebook_page_access_token", return_value=None),
            patch.object(main, "get_facebook_graph_api_version", return_value="v27.0"),
            patch.object(main, "validate_facebook_image_url"),
            patch.object(main, "publish_page_photo") as publish_photo,
            patch.object(main, "get_facebook_publish_api_key", return_value="publish-key"),
        ):
            crosspost_result = main._cross_post_to_facebook(self.session, crosspost)
            with self.assertRaises(HTTPException) as retry_error:
                main.retry_facebook_post(
                    retry.id,
                    self.session,
                    x_facebook_publish_key="publish-key",
                    current_user=USER,
                )

        self.session.refresh(crosspost)
        self.session.refresh(retry)
        self.assertEqual(crosspost_result["status"], "facebook_failed")
        self.assertIsNone(crosspost.facebook_publish_started_at)
        self.assertEqual(retry_error.exception.status_code, 503)
        self.assertIsNone(retry.facebook_publish_started_at)
        publish_photo.assert_not_called()

    def test_unknown_media_type_blocks_facebook_publish_and_retry_before_claim(self):
        facebook_post = self.create_post(platform="facebook", media_type="unknown")

        with (
            patch.object(
                main,
                "get_facebook_publish_api_key",
                return_value="publish-key",
            ),
            patch.object(main, "get_facebook_page_access_token") as credentials,
            patch.object(main, "publish_page_photo") as publish,
        ):
            with self.assertRaises(HTTPException) as publish_error:
                main.publish_facebook_post(
                    facebook_post.id,
                    self.session,
                    x_facebook_publish_key="publish-key",
                    current_user=USER,
                )

        self.session.refresh(facebook_post)
        self.assertEqual(publish_error.exception.status_code, 409)
        self.assertEqual(facebook_post.status, "pending")
        self.assertIsNone(facebook_post.facebook_publish_started_at)
        credentials.assert_not_called()
        publish.assert_not_called()

        for media_type, expected_status in (
            ("unknown", 409),
            ("video", 501),
            ("reel", 501),
        ):
            with self.subTest(retry_media_type=media_type):
                instagram_post = self.create_post(
                    media_type=media_type,
                    status="published",
                )
                instagram_post.instagram_media_id = "ig-media-id"
                self.session.commit()
                with (
                    patch.object(
                        main,
                        "get_facebook_publish_api_key",
                        return_value="publish-key",
                    ),
                    patch.object(
                        main,
                        "get_facebook_page_access_token",
                    ) as retry_credentials,
                    patch.object(main, "publish_page_photo") as retry_publish,
                ):
                    with self.assertRaises(HTTPException) as retry_error:
                        main.retry_facebook_post(
                            instagram_post.id,
                            self.session,
                            x_facebook_publish_key="publish-key",
                            current_user=USER,
                        )

                self.session.refresh(instagram_post)
                self.assertEqual(retry_error.exception.status_code, expected_status)
                self.assertEqual(instagram_post.status, "published")
                self.assertIsNone(instagram_post.facebook_publish_started_at)
                retry_credentials.assert_not_called()
                retry_publish.assert_not_called()

    def test_platform_media_url_restrictions_reject_unsupported_formats(self):
        with self.assertRaises(InstagramInputError):
            validate_public_image_url("https://cdn.example.com/image.png")
        with self.assertRaises(InstagramInputError):
            validate_public_video_url("https://cdn.example.com/video.mov")

    def test_facebook_video_and_reel_publishing_are_disabled_before_claim(self):
        for media_type in ("video", "reel"):
            with self.subTest(media_type=media_type):
                post = self.create_post(platform="facebook", media_type=media_type)
                with (
                    patch.object(
                        main,
                        "get_facebook_publish_api_key",
                        return_value="publish-key",
                    ),
                    patch.object(
                        main,
                        "get_facebook_page_access_token",
                    ) as credentials,
                    patch.object(main, "publish_page_photo") as publish_photo,
                ):
                    with self.assertRaises(HTTPException) as raised:
                        main.publish_facebook_post(
                            post.id,
                            self.session,
                            x_facebook_publish_key="publish-key",
                            current_user=USER,
                        )

                self.session.refresh(post)
                self.assertEqual(raised.exception.status_code, 501)
                self.assertEqual(post.status, "pending")
                self.assertIsNone(post.facebook_publish_started_at)
                self.assertIsNone(post.facebook_post_id)
                credentials.assert_not_called()
                publish_photo.assert_not_called()


if __name__ == "__main__":
    unittest.main()
