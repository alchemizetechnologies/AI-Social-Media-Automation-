"""No database connections, file uploads or external services."""
import io
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy.dialects import postgresql

import main
import publishing_scheduler as scheduler
import reel_compatibility as reels
from media_executables import MediaExecutableUnavailable
from models import FacebookReelJob, FacebookVideoJob, Post
from schma import PostCreate, PublishingRequest
from tests.test_facebook_reel_postgres import reel_statements


def profile(seconds=4):
    count = seconds * 30
    return {
        "format": {"tags": {"major_brand": "isom"}, "duration": str(seconds)},
        "streams": [
            dict(index=0, codec_type="video", codec_name="h264", codec_tag_string="avc1", width=1080, height=1920,
                 pix_fmt="yuv420p", field_order="progressive", avg_frame_rate="30/1",
                 r_frame_rate="30/1", time_base="1/30000", duration=str(seconds),
                 nb_frames=str(count), nal_length_size="4"),
            dict(index=1, codec_type="audio", codec_name="aac", profile="LC",
                 channels=2, sample_rate="48000", bit_rate="128000"),
        ],
        "packets": [dict(stream_index=0, pts=i*1000, pos="0", size="5",
                         flags="K_" if i % 60 == 0 else "__") for i in range(count)],
    }


class ReelTests(unittest.TestCase):
    def setUp(self):
        self.request = dict(caption="caption", media_type="reel", media_asset_id=uuid4(),
                            facebook_page_id="page", instagram_account_id="101")
        self.asset = SimpleNamespace(media_type="reel", storage_key="a"*32 + ".mp4",
                                     owner_user_id="alice", file_size=100, mime_type="video/mp4")
        self.stream = io.BytesIO(bytes([0, 0, 0, 1, 0x65]))

    def test_shared_binding(self):
        fb, ig = PublishingRequest(**self.request).children()
        self.assertEqual((fb.media_type, ig.media_type), ("reel", "reel"))
        self.assertEqual(fb.media_asset_id, ig.media_asset_id)
        self.assertIsNone(fb.instagram_account_id)
        self.assertIsNone(ig.facebook_page_id)
        self.assertEqual(fb.facebook_page_id, "page")
        self.assertEqual(ig.instagram_account_id, "101")

    def test_generic_post_response_exposes_reel_id_additively(self):
        post = Post(id=46, owner_user_id="alice", platform="facebook", media_type="reel",
                    facebook_post_id=None, user_id="external", user_name="Tester")
        without_reel = main._post_response(post)
        with_reel = main._post_response(post, "reel-123")
        self.assertIsNone(without_reel["facebook_reel_id"])
        self.assertEqual(with_reel["facebook_reel_id"], "reel-123")
        self.assertIsNone(with_reel["facebook_post_id"])

    def test_single_destinations(self):
        for key, target in (("facebook_page_id", "instagram"), ("instagram_account_id", "facebook")):
            child, = PublishingRequest(**{**self.request, key: None}).children()
            self.assertEqual(child.platform, target)

    def test_prepare_dual_posts_inspects_one_registered_asset(self):
        stub = Mock()
        self.asset.id = str(self.request["media_asset_id"])
        stub.query.return_value.filter.return_value.first.return_value = self.asset
        user = SimpleNamespace(internal_user_id="alice", user_id="external", user_name="Tester")
        with patch.object(main, "validate_facebook_page_target"), \
             patch.object(main, "validate_instagram_account_target"), \
             patch.object(main, "public_media_url", return_value="https://media.example.org/r.mp4"), \
             patch.object(reels, "open_verified_video_snapshot") as snapshot, \
             patch.object(reels, "_probe", return_value=profile()) as probe:
            snapshot.return_value.stream = self.stream
            posts = [main._prepare_post(child, stub, user) for child in PublishingRequest(**self.request).children()]
        probe.assert_called_once()
        snapshot.return_value.close.assert_called_once()
        self.assertEqual([post.platform for post in posts], ["facebook", "instagram"])
        for post in posts:
            self.assertEqual((post.owner_user_id, post.media_type, post.media_asset_id),
                             ("alice", "reel", self.asset.id))

    def test_legacy_and_injected_fields(self):
        with self.assertRaises(ValidationError):
            PostCreate(**self.request, platform="facebook")
        for extra in ({"owner_user_id": "other"}, {"media_url": "https://example.org/f.mp4"},
                      {"media_asset_id": None}, {"facebook_page_id": " "}):
            with self.assertRaises(ValidationError):
                PublishingRequest(**{**self.request, **extra})

    def test_manual_guard_and_ordinary_video_guard(self):
        post = Post(id=5, owner_user_id="alice", media_type="reel", platform="facebook")
        with patch.object(main.publishing, "is_managed", return_value=True):
            with self.assertRaises(HTTPException) as error:
                main._require_manual_post(Mock(), post, SimpleNamespace(internal_user_id="alice"))
            self.assertEqual(error.exception.status_code, 409)
        with self.assertRaises(HTTPException) as error:
            main._prepare_facebook_video_job(Mock(), post, "alice")
        self.assertEqual(error.exception.status_code, 409)

    def test_group_hold_is_correlated(self):
        sql = str(scheduler._candidate(datetime.now(timezone.utc),
                  scheduler._dispatchable()).compile(dialect=postgresql.dialect(),
                                                     compile_kwargs={"literal_binds": True}))
        self.assertIn("NOT (EXISTS", sql)
        self.assertIn("group_id = publishing_groups.id", sql)
        self.assertIn("platform = 'facebook'", sql)
        self.assertIn("media_type = 'reel'", sql)

    def test_snapshot_ownership_and_size(self):
        with patch.object(reels, "open_verified_video_snapshot") as snapshot:
            for key, value, status in (("owner_user_id", "bob", 404), ("media_type", "video", 422),
                                       ("storage_key", "../clip.mp4", 422), ("mime_type", "video/webm", 422),
                                       ("file_size", reels.MAX_REEL_BYTES+1, 422), ("file_size", 0, 422)):
                with patch.object(self.asset, key, value), self.assertRaises(HTTPException) as error:
                    reels.validate_reel_asset(self.asset, "alice")
                self.assertEqual(error.exception.status_code, status)
            snapshot.assert_not_called()

    def test_inspection_unavailable_fails_closed(self):
        with patch.object(reels, "open_verified_video_snapshot") as snapshot, \
             patch.object(reels, "resolve_media_executable", side_effect=MediaExecutableUnavailable), \
             self.assertRaises(HTTPException) as error:
            reels.validate_reel_asset(self.asset, "alice")
        self.assertEqual(error.exception.status_code, 503)
        snapshot.return_value.close.assert_called_once()

    def test_profile_boundaries_and_optional_audio(self):
        for seconds in (3, 90):
            data = profile(seconds)
            reels.validate_profile(data, self.stream)
            data["streams"].pop()
            reels.validate_profile(data, self.stream)
        for seconds in (2, 91):
            with self.assertRaises(ValueError):
                reels.validate_profile(profile(seconds), self.stream)

    def test_incompatible_streams(self):
        for index, changes in (
            (0, dict(width=720)), (0, dict(width=360, height=640)), (0, dict(pix_fmt="yuv444p")),
            (0, dict(width=2160, height=3840)), (0, dict(codec_tag_string="other")),
            (0, dict(side_data_list=[dict(rotation=90)])), (0, dict(field_order="tt")),
            (0, dict(codec_name="vp8")), (0, dict(avg_frame_rate="23")), (0, dict(r_frame_rate="61")),
            (1, dict(profile="HE-AAC")), (1, dict(channels=1)), (1, dict(sample_rate="44100")),
            (1, dict(bit_rate="96000")),
        ):
            data = profile()
            data["streams"][index].update(changes)
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                reels.validate_profile(data, self.stream)

    def test_timing_and_decoder_refresh(self):
        for change in (dict(pts=400), dict(flags="K_")):
            data = profile()
            data["packets"][1].update(change)
            with self.assertRaises(ValueError):
                reels.validate_profile(data, self.stream)
        with self.assertRaises(ValueError):
            reels.validate_profile(profile(), io.BytesIO(bytes([0, 0, 0, 1, 0x41])))

    def test_postgres_ddl_and_isolation(self):
        schema = "test_instagram011_publish_" + "1"*32
        scoped = reel_statements(schema)
        self.assertTrue(all(schema + "." in sql and "public." not in sql for sql in scoped))
        with self.assertRaises(ValueError):
            reel_statements("public")
        self.assertEqual(len(FacebookReelJob.__table__.foreign_key_constraints), 4)
        self.assertNotIn("facebook_video_id", FacebookReelJob.__table__.c)
        self.assertNotIn("remote_reel_id", FacebookVideoJob.__table__.c)
