import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4
from unittest.mock import patch
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import authentication
import campaign_routes
import main
from database import Base
from models import CampaignPost, Post, PublishingDestination, PublishingGroup, User
import campaigns


class CampaignApiTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)
        with self.Session.begin() as db:
            db.add_all([User(id="alice"), User(id="bob")])
        def get_db():
            with self.Session() as db:
                yield db
        self.user = authentication.AuthenticatedUser("external", "Test", "alice", "session")
        self.other = authentication.AuthenticatedUser("external2", "Other", "bob", "session2")
        from fastapi.testclient import TestClient
        self.client = TestClient(main.app)
        self.overrides = main.app.dependency_overrides
        self.overrides[campaign_routes.get_db] = get_db
        self.overrides[authentication.get_current_user] = lambda: self.user

    def tearDown(self):
        self.overrides.clear()
        self.engine.dispose()

    def create(self, **changes):
        body = {"name": "Launch", "description": "desc", "start_date": "2027-01-01T00:00:00Z",
                "end_date": "2027-01-31T23:59:59Z", **changes}
        return self.client.post("/campaigns", json=body)

    def test_crud_pagination_filter_and_soft_delete(self):
        first = self.create().json()
        self.create(name="Other")
        self.assertEqual(self.client.get("/campaigns?page=1&page_size=1").json()["total"], 2)
        self.assertEqual(self.client.get("/campaigns?status=draft").json()["total"], 2)
        self.assertEqual(self.client.get(f"/campaigns/{first['id']}").status_code, 200)
        self.assertEqual(self.client.patch(f"/campaigns/{first['id']}", json={"name": "Updated"}).json()["name"], "Updated")
        self.assertEqual(self.client.delete(f"/campaigns/{first['id']}").status_code, 204)
        self.assertEqual(self.client.get(f"/campaigns/{first['id']}").status_code, 404)

    def test_unauthenticated_and_cross_user_are_denied(self):
        self.overrides.pop(authentication.get_current_user)
        self.assertEqual(self.client.get("/campaigns").status_code, 401)
        self.overrides[authentication.get_current_user] = lambda: self.user
        item = self.create().json()
        self.overrides[authentication.get_current_user] = lambda: self.other
        self.assertEqual(self.client.get(f"/campaigns/{item['id']}").status_code, 404)
        self.assertEqual(self.client.patch(f"/campaigns/{item['id']}", json={"name": "x"}).status_code, 404)

    def test_validation(self):
        self.assertEqual(self.create(name="   ").status_code, 422)
        self.assertEqual(self.create(start_date="2027-02-01T00:00:00Z").status_code, 422)
        self.assertEqual(self.create(start_date="2027-01-01T00:00:00").status_code, 422)

    def test_date_conflict_and_valid_change(self):
        item = self.create().json()
        with self.Session.begin() as db:
            group = PublishingGroup(id=str(uuid4()), owner_user_id="alice", idempotency_key="k",
                request_hash="a" * 64, caption="x", media_asset_id=str(uuid4()), media_type="image",
                scheduled_at=datetime(2027, 1, 15, tzinfo=timezone.utc),
                created_at=datetime.now(timezone.utc), updated_at=datetime.now(timezone.utc))
            db.add(group); db.flush()
            db.add(CampaignPost(campaign_id=item["id"], owner_user_id="alice", post_id=1,
                                publishing_group_id=group.id))
        with self.Session.begin() as db:
            db.add(Post(id=1, owner_user_id="alice", caption="x", media_type="image"))
        self.assertEqual(self.client.patch(f"/campaigns/{item['id']}",
            json={"end_date": "2027-01-10T00:00:00Z"}).status_code, 409)
        self.assertEqual(self.client.patch(f"/campaigns/{item['id']}",
            json={"end_date": "2027-01-20T00:00:00Z"}).status_code, 200)

    def test_csrf_is_enforced_by_real_auth_dependency(self):
        self.overrides.pop(authentication.get_current_user)
        session = SimpleNamespace(session_id="session", user_id="external", internal_user_id="alice",
                                  user_name="Test", csrf_token="expected")
        with patch.object(authentication, "decode_backend_session", return_value=session), \
             patch.object(authentication, "_is_backend_session_active", return_value=True):
            self.client.cookies.set("backend_session", "opaque")
            self.assertIn(self.client.post("/campaigns", json={"name": "x",
                "start_date": "2027-01-01T00:00:00Z", "end_date": "2027-01-02T00:00:00Z"}).status_code, (403, 401))
