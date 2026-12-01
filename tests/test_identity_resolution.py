import os
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session

import authentication
from database import Base
from identity_resolution import IdentityResolutionError, resolve_internal_user_id
from models import User, UserIdentity
from fastapi.security import HTTPAuthorizationCredentials


class IdentityResolutionTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite:///:memory:")
        event.listen(self.engine, "connect", self.enable_foreign_keys)
        Base.metadata.create_all(self.engine)
        self.db = Session(self.engine)

    @staticmethod
    def enable_foreign_keys(connection, _record):
        cursor = connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    def tearDown(self):
        self.db.close()
        self.engine.dispose()

    def test_exact_verified_identity_resolves_to_existing_internal_user(self):
        first_id = resolve_internal_user_id(
            self.db,
            provider="oidc",
            authority="https://issuer.example",
            subject="verified-subject",
        )
        second_id = resolve_internal_user_id(
            self.db,
            provider="oidc",
            authority="https://issuer.example",
            subject="verified-subject",
        )

        self.assertEqual(first_id, second_id)
        identity = self.db.scalar(
            select(UserIdentity).where(UserIdentity.user_id == first_id)
        )
        self.assertEqual(identity.subject, "verified-subject")
        self.assertEqual(self.db.query(UserIdentity).count(), 1)

    def test_same_subject_from_other_authority_or_provider_is_not_linked(self):
        oidc_user_id = resolve_internal_user_id(
            self.db,
            provider="oidc",
            authority="https://issuer-one.example",
            subject="same-subject",
        )
        other_issuer_user_id = resolve_internal_user_id(
            self.db,
            provider="oidc",
            authority="https://issuer-two.example",
            subject="same-subject",
        )
        facebook_user_id = resolve_internal_user_id(
            self.db,
            provider="facebook",
            authority="facebook-app-123",
            subject="same-subject",
        )

        self.assertEqual(len({oidc_user_id, other_issuer_user_id, facebook_user_id}), 3)

    def test_invalid_identity_is_rejected_without_creating_a_user(self):
        for provider, authority, subject in (
            ("oidc", "", "subject"),
            ("unknown", "https://issuer.example", "subject"),
            ("facebook", "facebook-app-123", ""),
        ):
            with self.subTest(provider=provider, authority=authority, subject=subject):
                with self.assertRaises(IdentityResolutionError):
                    resolve_internal_user_id(
                        self.db,
                        provider=provider,
                        authority=authority,
                        subject=subject,
                    )

        self.assertEqual(self.db.query(UserIdentity).count(), 0)
        self.assertEqual(self.db.query(User).count(), 0)

    def test_oidc_authentication_maps_verified_issuer_and_subject_only(self):
        issuer = "https://issuer.example"
        signing_key = SimpleNamespace(key="test-signing-key")
        with (
            patch.dict(
                os.environ,
                {"OIDC_ISSUER": issuer, "OIDC_AUDIENCE": "test-audience"},
                clear=False,
            ),
            patch.object(authentication, "SessionLocal", return_value=self.db),
            patch.object(
                authentication,
                "_jwks_client",
                return_value=SimpleNamespace(
                    get_signing_key_from_jwt=lambda _token: signing_key
                ),
            ),
            patch.object(
                authentication.jwt,
                "decode",
                return_value={
                    "sub": "verified-subject",
                    "name": "Verified Name",
                    "email": "same@example.invalid",
                },
            ) as decode,
        ):
            credentials = HTTPAuthorizationCredentials(
                scheme="Bearer",
                credentials="test-token",
            )
            first = authentication._authenticate_oidc(credentials)
            second = authentication._authenticate_oidc(credentials)

        self.assertEqual(first.internal_user_id, second.internal_user_id)
        self.assertEqual(first.user_id, "verified-subject")
        self.assertEqual(first.user_name, "Verified Name")
        identity = self.db.scalar(
            select(UserIdentity).where(UserIdentity.user_id == first.internal_user_id)
        )
        self.assertEqual(identity.provider, "oidc")
        self.assertEqual(identity.authority, issuer)
        self.assertEqual(identity.subject, "verified-subject")
        self.assertEqual(self.db.query(UserIdentity).count(), 1)
        self.assertEqual(decode.call_count, 2)
