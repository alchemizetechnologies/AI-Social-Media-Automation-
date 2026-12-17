import unittest
from unittest.mock import patch

from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session

import main
from authentication import AuthenticatedUser
from database import Base
from models import InstagramAccountCredential, InstagramBusinessConnection, Post, User
from schma import PostCreate


OWNER = AuthenticatedUser(user_id="owner", user_name="Owner", internal_user_id="owner")
PHOTO = {
    "caption": "Account selection",
    "platform": "instagram",
    "media_type": "image",
    "media_url": "https://cdn.example.com/photo.jpg",
}


class InstagramAccountTargetTests(unittest.TestCase):
    def setUp(self):
        engine = create_engine("sqlite:///:memory:")
        self.addCleanup(engine.dispose)

        @event.listens_for(engine, "connect")
        def enable_foreign_keys(connection, _record):
            connection.execute("PRAGMA foreign_keys=ON")

        Base.metadata.create_all(engine)
        self.db = Session(engine)
        self.addCleanup(self.db.close)
        self.db.add_all([User(id="owner"), User(id="other")])
        self.db.commit()

    def connect(self, account_id, owner="owner", active=True, status="active"):
        connection = InstagramBusinessConnection(
            internal_user_id=owner,
            client_business_id=account_id,
            config_id="1",
            connection_status=status,
            token_expiry_kind="never",
            encrypted_system_user_token=b"fixture" if status == "active" else None,
        )
        self.db.add(connection)
        self.db.flush()
        self.db.add(InstagramAccountCredential(
            internal_user_id=owner,
            instagram_user_id=account_id,
            business_connection_id=connection.id,
            is_active=active,
        ))
        self.db.commit()

    def create(self, **fields):
        with patch.object(main, "validate_public_image_url"):
            return main.create_post(PostCreate(**PHOTO, **fields), db=self.db, current_user=OWNER)

    def reject(self, account_id, status):
        with self.assertRaises(HTTPException) as raised:
            self.create(instagram_account_id=account_id)
        self.assertEqual(raised.exception.status_code, status)
        self.assertEqual(self.db.query(Post).count(), 0)
        return raised.exception.detail

    def test_explicit_selection_persists_and_is_visible_to_owner(self):
        self.connect("101")
        self.connect("102")
        created = self.create(instagram_account_id="102")
        self.db.expunge_all()
        post = self.db.get(Post, created["post_id"])
        self.assertEqual(post.owner_user_id, OWNER.internal_user_id)
        self.assertEqual(post.instagram_account_id, "102")
        detail = main.get_post_by_id(post.id, db=self.db, current_user=OWNER)
        history = main.get_post_history(page=1, page_size=20, db=self.db, current_user=OWNER)
        for result in (created, detail, history["items"][0]):
            self.assertEqual(result["instagram_account_id"], "102")
            self.assertFalse(any("token" in key for key in result))

    def test_no_implicit_selection_or_backfill(self):
        legacy = self.create()
        self.connect("101")
        untargeted = self.create()
        self.create(instagram_account_id="101")
        self.db.expunge_all()
        for result in (legacy, untargeted):
            self.assertIsNone(result["instagram_account_id"])
            self.assertIsNone(self.db.get(Post, result["post_id"]).instagram_account_id)

    def test_foreign_and_unknown_are_indistinguishable(self):
        self.connect("101", owner="other")
        self.assertEqual(self.reject("101", 404), self.reject("999", 404))

    def test_missing_business_link(self):
        self.db.add(InstagramAccountCredential(
            internal_user_id="owner", instagram_user_id="101",
            is_active=True, encrypted_access_token=b"fixture",
        ))
        self.db.commit()
        self.reject("101", 404)

    def test_inactive_account(self):
        self.connect("101", active=False)
        self.reject("101", 409)

    def test_unavailable_business_connections(self):
        for index, status in enumerate(("disconnected", "revoked", "reauth_required")):
            with self.subTest(status=status):
                self.connect(str(index), status=status)
                self.reject(str(index), 409)

    def test_invalid_account_ids(self):
        for value in (123, True, "", " 1", "1 ", "1\n", "1/2", "１２", "1" * 65):
            with self.subTest(value=value), self.assertRaises(ValidationError):
                PostCreate(**PHOTO, instagram_account_id=value)
