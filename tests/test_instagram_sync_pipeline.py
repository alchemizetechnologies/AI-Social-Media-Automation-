"""No remote calls. All state is in-memory or temporary synthetic media."""
from datetime import datetime, timedelta, timezone
import io
import os
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from sqlalchemy import select, update

import instagram_media_discovery as graph
import instagram_media_import as media
import instagram_sync_pipeline as pipeline
from models import (InstagramAutoSyncItem as Item, InstagramAutoSyncSettings as Settings,
                    FacebookPageCredential, MediaAsset, Post, PublishingGroup)
from tests.test_publishing_groups import PublishingFixture

NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)
URL = "https://scontent.cdninstagram.com/photo.jpg?signature=fixture"
ROW = dict(id="123", media_type="IMAGE", media_product_type="FEED", media_url=URL,
           timestamp="2026-01-01T05:31:00+0530", caption="Hello 🌿\n#test")
SOURCE = graph.parse(ROW)


class DiscoveryTests(unittest.TestCase):
    def test_time_classification_and_unsupported(self):
        self.assertEqual(SOURCE.published, NOW + timedelta(minutes=1))
        self.assertEqual(SOURCE.kind, "image")
        for product, kind in (("FEED", "video"), ("REELS", "reel")):
            self.assertEqual(graph.parse(dict(ROW, media_type="VIDEO", media_product_type=product)).kind, kind)
        for bad in (dict(media_type="CAROUSEL_ALBUM"), dict(media_product_type="STORY"),
                    dict(media_type="VIDEO", media_product_type=None)):
            self.assertIsNone(graph.parse(dict(ROW, **bad)))
        with self.assertRaises(graph.SyncError):
            graph.parse(dict(ROW, timestamp="2026-01-01"))
        self.assertNotIn(URL, repr(SOURCE))

    def test_cursor_replay_and_bounds(self):
        pages = [dict(data=[ROW, dict(ROW, id="5", timestamp=NOW.isoformat())],
                      paging=dict(next="https://example.org", cursors=dict(after="safe-cursor"))),
                 dict(data=[ROW, dict(ROW, id="6", timestamp=(NOW + timedelta(days=1)).isoformat())])]
        with patch.object(graph, "_get", side_effect=pages) as get:
            self.assertEqual(graph.discover("fixture", "101", NOW, NOW + timedelta(minutes=2)), [SOURCE])
            self.assertEqual(get.call_args.args[1], "101/media")
            self.assertEqual(get.call_args.args[2]["after"], "safe-cursor")
        with patch.object(graph, "_get", return_value=pages[0]), self.assertRaisesRegex(graph.SyncError, "cursor"):
            graph.discover("fixture", "101", NOW, NOW)

    def test_rate_limit_and_owner_proof(self):
        with (patch.object(graph, "get_instagram_graph_api_version", return_value="v27.0"),
              patch.object(graph.http.client, "HTTPSConnection") as https):
            response = https.return_value.getresponse.return_value
            response.status = 429
            response.getheader.return_value = "600"
            with self.assertRaises(graph.SyncError) as caught:
                graph.discover("fixture", "101", NOW, NOW)
            self.assertEqual(caught.exception.delay, 600)
            self.assertNotIn("fixture", https.return_value.request.call_args.args[1])
        with patch.object(graph, "_get", return_value=dict(ROW, owner={"id": "102"})):
            with self.assertRaisesRegex(graph.SyncError, "source_mismatch"):
                graph.refresh("fixture", "101", "123")


class SecurityTests(unittest.TestCase):
    def test_denied_hosts_credentials_ports_schemes(self):
        for url in ("http://s.fbcdn.net/a", "https://s.fbcdn.net.evil.org/a", "https://127.0.0.1",
                    "https://user@s.fbcdn.net/", "https://s.fbcdn.net:444/x", "https://s.fbcdn.net/\\x",
                    "https://s.fbcdn.net/\nx", "https://s.fbcdn.net/#x"):
            with self.subTest(url=url), self.assertRaises(graph.SyncError):
                media._target(url)

    def test_private_or_mixed_dns_rejected_and_public_address_pinned(self):
        def addr(ip):
            return (socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 443))
        context = Mock()
        conn = media._PinnedHTTPS("s.fbcdn.net", context=context, timeout=10)
        with patch.object(socket, "getaddrinfo") as resolve, patch.object(socket, "socket") as sock:
            public = addr("8.8.8.8")
            for ip in ("127.0.0.1", "10.0.0.1", "169.254.169.254", "::1", "::ffff:127.0.0.1"):
                resolve.return_value = [public, addr(ip)]
                with self.assertRaises(graph.SyncError):
                    conn.connect()
            sock.assert_not_called()
            resolve.return_value = [public]
            conn.connect()
            sock.return_value.connect.assert_called_once_with(("8.8.8.8", 443))
            context.wrap_socket.assert_called_once_with(sock.return_value, server_hostname="s.fbcdn.net")

    def test_redirect_revalidation_and_stream_limit(self):
        with patch.object(media, "_PinnedHTTPS") as conn:
            reply = conn.return_value.getresponse.return_value
            reply.status = 302
            reply.getheader.return_value = "https://example.org/image"
            with self.assertRaises(graph.SyncError):
                media._download(URL, io.BytesIO(), "image")
            self.assertEqual(conn.call_count, 1)
            reply.status = 200
            reply.getheader.side_effect = lambda k, default=None: default
            reply.read1.side_effect = [b"123", b"45"]
            with patch.dict(media.LIMITS, image=4), self.assertRaisesRegex(graph.SyncError, "size"):
                media._download(URL, io.BytesIO(), "image")
            reply.getheader.side_effect = lambda k, default=None: "999999999" if k == "Content-Length" else default
            with self.assertRaisesRegex(graph.SyncError, "size"):
                media._download(URL, io.BytesIO(), "image")

    def test_missing_and_forged_media_rejected_before_storage(self):
        with patch.object(media.storage, "save_uploaded_media") as save:
            with self.assertRaisesRegex(graph.SyncError, "media_unavailable"):
                media.import_media(None, "reel")
            with patch.object(media, "_download", side_effect=lambda url, out, kind: out.write(b"not media")):
                with self.assertRaisesRegex(graph.SyncError, "unsupported_format"):
                    media.import_media(URL, "image")
            save.assert_not_called()

    def test_download_deadline_and_truncated_response(self):
        response = Mock()
        response.getheader.side_effect = lambda k, default=None: "6" if k == "Content-Length" else default
        with self.assertRaisesRegex(graph.SyncError, "timeout"):
            media._stream(response, io.BytesIO(), 10, -1)
        response.read1.side_effect = [b"abc", b""]
        with self.assertRaisesRegex(graph.SyncError, "incomplete"):
            media._stream(response, io.BytesIO(), 10, float("inf"))

    @unittest.skipUnless(os.getenv("RUN_LOCAL_REEL_PROBE") == "1", "Requires FFmpeg")
    def test_real_local_decoder_and_storage(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, MEDIA_STORAGE_DIR=folder,
                                                                PUBLIC_MEDIA_BASE_URL="https://media.example.org"):
            for kind in ("image", "video", "reel"):
                path = Path(folder) / ("input.jpg" if kind == "image" else "input.mp4")
                opts = ["-frames:v", "1"] if kind == "image" else [
                    "-t", "4", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-g", "60", "-sc_threshold", "0"]
                subprocess.run([shutil.which("ffmpeg"), "-y", "-nostdin", "-v", "error", "-f", "lavfi",
                                "-i", "testsrc2=size=540x960:rate=30", *opts, str(path)], timeout=30, check=True)
                with patch.object(media, "_download", side_effect=lambda url, out, k: out.write(path.read_bytes())):
                    saved = media.import_media(URL, kind)
                self.assertEqual(saved["media_type"], kind)
                self.assertEqual((Path(folder) / saved["filename"]).read_bytes(), path.read_bytes())
            with patch.object(media, "_download", side_effect=lambda url, out, k: out.write(b"\xff\xd8\xffbad")):
                with self.assertRaises(graph.SyncError):
                    media.import_media(URL, "image")


class PipelineTests(PublishingFixture):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.dict(os.environ, INSTAGRAM_AUTO_SYNC_ENABLED="1"))
        self.time = self.enterContext(patch.object(pipeline, "database_now", return_value=NOW + timedelta(hours=1)))
        self.token = self.enterContext(patch.object(pipeline, "get_instagram_business_connection_token",
                                                   return_value="fixture"))
        self.scan = self.enterContext(patch.object(pipeline, "discover", return_value=[SOURCE]))
        self.refresh = self.enterContext(patch.object(pipeline, "refresh", return_value=SOURCE))
        self.download = self.enterContext(patch.object(pipeline, "import_media", return_value=dict(
            filename="b"*32 + ".jpg", mime_type="image/jpeg", size_bytes=123, sha256_hex="b"*64)))
        self.cleanup = self.enterContext(patch.object(pipeline, "delete_uploaded_media"))
        with self.session.begin() as db:
            db.add(Settings(owner_user_id="alice", instagram_account_id="101", facebook_page_id="alice-page",
                            enabled=True, native_sharing_disabled_confirmed=True, activated_at=NOW, next_poll_at=NOW))

    def poll(self):
        return pipeline.poll_once(self.session, "alice")

    def consume(self):
        return pipeline.import_once(self.session, "alice")

    def test_duplicate_scan_interleaved_import_and_caption(self):
        self.scan.return_value = [SOURCE, SOURCE]
        self.assertEqual(self.poll(), "scanned")
        self.time.return_value += timedelta(minutes=6)
        self.poll()
        def overlap(*args):
            self.assertEqual(self.consume(), "idle")
            return SOURCE
        self.refresh.side_effect = overlap
        self.assertEqual(self.consume(), "imported")
        self.assertEqual(self.consume(), "idle")
        self.download.assert_called_once()
        with self.session() as db:
            item = db.scalars(select(Item)).one()
            self.assertEqual(item.caption, ROW["caption"])
            self.assertEqual(db.get(MediaAsset, item.media_asset_id).owner_user_id, "alice")
            self.assertEqual(db.query(PublishingGroup).count(), 0)

    def test_exclude_backend_and_missing_url(self):
        with self.session.begin() as db:
            db.add(Post(owner_user_id="alice", instagram_account_id="101", instagram_media_id="123",
                        platform="instagram", status="published"))
        music = graph.parse(dict(ROW, id="125", media_type="VIDEO", media_product_type="REELS",
                                 media_audio_type="MUSIC"))
        self.scan.return_value = [SOURCE, graph.parse(dict(ROW, id="124", media_url=None)), music]
        self.poll()
        with self.session() as db:
            self.assertEqual(set(db.scalars(select(Item.reason))),
                             {"backend_published", "media_unavailable", "music_rights_unverified"})
        self.assertEqual(self.consume(), "idle")
        self.download.assert_not_called()

    def test_defer_then_recheck_after_reconciliation(self):
        with self.session.begin() as db:
            db.add(Post(owner_user_id="alice", instagram_account_id="101", platform="instagram",
                        status="reconciliation_required"))
        self.poll()
        with self.session.begin() as db:
            self.assertEqual(db.scalar(select(Item.status)), "deferred")
            db.execute(update(Post).values(instagram_media_id="123", status="published"))
        self.time.return_value += timedelta(days=500)
        self.assertEqual(self.consume(), "skipped")
        self.refresh.assert_not_called()

    def test_owner_preferences_and_revocation(self):
        self.assertEqual(pipeline.import_once(self.session, "bob"), "inactive")
        with self.session.begin() as db:
            db.execute(update(Settings).values(sync_reels=False, include_caption=False))
        self.scan.return_value = [SOURCE, graph.parse(dict(ROW, id="124", media_type="VIDEO", media_product_type="REELS"))]
        self.poll()
        with self.session.begin() as db:
            self.assertEqual(db.scalars(select(Item.caption)).one(), "")
            db.execute(update(FacebookPageCredential).values(is_active=False, encrypted_access_token=None))
        self.assertEqual(self.consume(), "inactive")
        self.download.assert_not_called()

    def test_rate_limit_preserves_checkpoint_and_retry(self):
        self.scan.side_effect = graph.SyncError("rate_limited", True, 900)
        self.assertEqual(self.poll(), "rate_limited")
        self.assertEqual(self.poll(), "idle")
        with self.session() as db:
            self.assertIsNone(db.get(Settings, "alice").last_polled_at)
        self.time.return_value += timedelta(minutes=16)
        self.scan.side_effect = None
        self.poll()
        self.refresh.side_effect = graph.SyncError("provider_unavailable", True)
        self.assertEqual(self.consume(), "retry_wait")
        self.assertEqual(self.consume(), "idle")
        self.time.return_value += timedelta(minutes=3)
        self.refresh.side_effect = None
        self.assertEqual(self.consume(), "imported")
        with self.session() as db:
            self.assertEqual(db.scalars(select(Item.attempt_count)).one(), 2)

    def test_disconnect_during_download_cleans_file(self):
        self.poll()
        def revoke(*args):
            with self.session.begin() as db:
                db.execute(update(Settings).values(enabled=False, native_sharing_disabled_confirmed=False,
                                                   activated_at=None, next_poll_at=None))
            return self.download.return_value
        self.download.side_effect = revoke
        self.assertEqual(self.consume(), "skipped")
        self.cleanup.assert_called_once()
        with self.session() as db:
            self.assertIsNone(db.scalar(select(Item.media_asset_id)))

    def test_expired_lease_cannot_overwrite_replacement(self):
        self.poll()
        def supersede(*args):
            self.download.side_effect = None
            self.time.return_value += timedelta(minutes=6)
            self.assertEqual(self.consume(), "imported")
            return dict(self.download.return_value, filename="c"*32 + ".jpg")
        self.download.side_effect = supersede
        self.assertEqual(self.consume(), "stale")
        self.cleanup.assert_called_once_with("c"*32 + ".jpg")
        with self.session() as db:
            item = db.scalars(select(Item)).one()
            self.assertEqual(item.status, "imported")
            self.assertEqual(db.get(MediaAsset, item.media_asset_id).storage_key, "b"*32 + ".jpg")

    def test_poll_window_and_throttle_shared_with_import(self):
        self.time.return_value = NOW + timedelta(days=7)
        self.poll()
        self.assertEqual(self.scan.call_args.args[2:], (NOW, NOW + timedelta(days=1)))
        self.refresh.side_effect = graph.SyncError("rate_limited", True, 1200)
        self.assertEqual(self.consume(), "retry_wait")
        self.time.return_value += timedelta(minutes=10)
        self.assertEqual(self.poll(), "idle")
        self.assertEqual(self.consume(), "rate_limited")
        self.scan.assert_called_once()

    def test_source_reconciled_during_download(self):
        self.poll()
        def reconcile(*args):
            with self.session.begin() as db:
                db.add(Post(owner_user_id="alice", instagram_account_id="101",
                            instagram_media_id="123", platform="instagram", status="published"))
            return self.download.return_value
        self.download.side_effect = reconcile
        self.assertEqual(self.consume(), "skipped")
        self.cleanup.assert_called_once()
        with self.session() as db:
            self.assertEqual(db.scalar(select(Item.reason)), "backend_published")
