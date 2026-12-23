import socket
import sys
import unittest
import json
import tempfile
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from campaign_api_smoke_helper import probe_meta_block, route_manifest, http_smoke


class CampaignApiSmokeMetaBlockTests(unittest.TestCase):
    def test_active_blocker_returns_marker_success(self):
        with patch("loadtest_meta_block.guarded_getaddrinfo", side_effect=OSError(
                "Meta network blocked by isolated load-test policy")):
            with patch("builtins.print") as output:
                self.assertEqual(probe_meta_block(), 0)
                output.assert_called_once_with("META_BLOCKED_OK")

    def test_inactive_blocker_fails_closed(self):
        with patch("loadtest_meta_block.guarded_getaddrinfo", side_effect=OSError("other failure")):
            self.assertEqual(probe_meta_block(), 2)

    def test_unexpected_exception_fails_closed(self):
        with patch("loadtest_meta_block.guarded_getaddrinfo", side_effect=RuntimeError("unexpected")):
            self.assertEqual(probe_meta_block(), 2)

    def test_successful_dns_resolution_fails_closed(self):
        with patch("loadtest_meta_block.guarded_getaddrinfo", return_value=[(socket.AF_INET,)]):
            self.assertEqual(probe_meta_block(), 1)

    def test_application_docs_contract_is_explicit(self):
        source = (Path(__file__).resolve().parents[1] / "main.py").read_text(encoding="utf-8")
        self.assertIn("FastAPI(docs_url=None)", source)
        self.assertIn('@app.get("/docs", include_in_schema=False)', source)

    def test_smoke_session_subject_matches_real_decoder_requirements(self):
        import os
        from facebook_oauth import FacebookProfile, create_backend_session, decode_backend_session
        with patch.dict(os.environ, {"BACKEND_SESSION_SIGNING_KEY": "smoke-signing-key-32-bytes-minimum-value"}):
            profile = FacebookProfile(user_id="facebook:campaign-api-smoke-test", user_name="Synthetic", authority="synthetic", subject="campaign-api-smoke-test")
            token, csrf, session_id, _ = create_backend_session(profile, "00000000-0000-0000-0000-000000000001")
            decoded = decode_backend_session(token)
        self.assertEqual(decoded.user_id, profile.user_id)
        self.assertEqual(decoded.csrf_token, csrf)
        self.assertEqual(decoded.session_id, session_id)

    def test_route_manifest_excludes_schema_false_routes_and_preserves_methods(self):
        root = Path(__file__).resolve().parents[1]
        manifest = route_manifest([(root / "main.py", "/")])
        self.assertNotIn("/docs", manifest)
        self.assertIn("/posts/create", manifest)
        self.assertIn("POST", manifest["/posts/create"])

    def test_campaign_manifest_applies_router_prefix(self):
        root = Path(__file__).resolve().parents[1]
        manifest = route_manifest([(root / "campaign_routes.py", "/campaigns")])
        self.assertIn("/campaigns", manifest)
        self.assertIn("/campaigns/{campaign_id}/posts", manifest)
        self.assertIn("POST", manifest["/campaigns/{campaign_id}/posts"])

    def test_route_manifest_accepts_bom_and_non_bom_without_changing_paths(self):
        import tempfile
        root = Path(__file__).resolve().parents[1]
        source = '@app.get("/exact/")\ndef exact(): pass\n'
        with tempfile.TemporaryDirectory() as directory:
            plain = Path(directory) / "plain.py"
            bom = Path(directory) / "bom.py"
            plain.write_text(source, encoding="utf-8")
            bom.write_text(source, encoding="utf-8-sig")
            self.assertEqual(route_manifest([(plain, "")]), {"/exact/": ["GET"]})
            self.assertEqual(route_manifest([(bom, "")]), {"/exact/": ["GET"]})

    def test_urllib_transport_captures_auth_csrf_payloads_and_statuses(self):
        class Response:
            def __init__(self, status, body): self.status, self.body = status, body
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def read(self): return self.body.encode()
        class FakeOpener:
            def __init__(self): self.requests = []; self.responses = iter([
                Response(200, '{}'), Response(200, '<html/>'), Response(200, '<html/>'),
                Response(200, '{"paths":{}}'), Response(401, '{"detail":"Authentication required."}'),
                Response(200, '{}'), Response(403, '{"detail":"CSRF"}'),
                Response(403, '{"detail":"CSRF"}'), Response(200, '{}')])
            def open(self, request, timeout): self.requests.append(request); return next(self.responses)
        fake = FakeOpener()
        with tempfile.TemporaryDirectory() as directory:
            session = Path(directory) / "session.json"; baseline = Path(directory) / "baseline.json"; campaign = Path(directory) / "campaign.json"
            session.write_text(json.dumps({"session":"session-token","csrf":"csrf-token"}))
            baseline.write_text(json.dumps({})); campaign.write_text(json.dumps({}))
            with patch("urllib.request.build_opener", return_value=fake):
                http_smoke("http://127.0.0.1:8001", str(session), str(baseline), str(campaign))
        self.assertEqual(len(fake.requests), 9)
        authenticated = fake.requests[5]
        self.assertIn("__Host-backend_session=session-token", authenticated.get_header("Cookie"))
        self.assertIn("__Host-backend_csrf=csrf-token", authenticated.get_header("Cookie"))
        self.assertIsNone(authenticated.data)
        missing = fake.requests[6]
        self.assertNotIn("__Host-backend_csrf", missing.get_header("Cookie"))
        self.assertEqual(json.loads(fake.requests[6 + 0].data), {"name":"synthetic-smoke", "start_date":"2027-01-01T00:00:00Z", "end_date":"2027-02-01T00:00:00Z"})
        self.assertEqual(fake.requests[7].get_header("X-csrf-token"), "mismatch")
        self.assertEqual(fake.requests[8].get_header("X-csrf-token"), "csrf-token")
