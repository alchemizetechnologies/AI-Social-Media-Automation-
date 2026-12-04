import base64
import json
import os
import unittest
from datetime import datetime, timedelta, timezone
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

import instagram_oauth
from instagram_oauth import (
    INSTAGRAM_REQUIRED_PERMISSIONS,
    InstagramOAuthError,
    InstagramOAuthSettings,
    begin_instagram_login,
    complete_instagram_authorization,
    complete_instagram_unified_login,
    discover_assigned_instagram_accounts,
    discover_instagram_client_business_id,
    exchange_instagram_authorization_code,
    get_instagram_oauth_settings,
    verify_instagram_access_token,
)


SETTINGS = InstagramOAuthSettings(
    app_id="123456789",
    app_secret="test-meta-app-secret",
    config_id="1093507137047407",
    redirect_uri="https://api.example.test/integrations/instagram/callback",
    graph_api_version="v27.0",
    token_expiry_kind="never",
)
TEST_ENV = {
    "INSTAGRAM_UNIFIED_LOGIN_APP_ID": SETTINGS.app_id,
    "INSTAGRAM_UNIFIED_LOGIN_APP_SECRET": SETTINGS.app_secret,
    "INSTAGRAM_UNIFIED_LOGIN_CONFIG_ID": SETTINGS.config_id,
    "INSTAGRAM_UNIFIED_LOGIN_REDIRECT_URI": SETTINGS.redirect_uri,
    "INSTAGRAM_UNIFIED_LOGIN_TOKEN_EXPIRY_KIND": "never",
    "INSTAGRAM_GRAPH_API_VERSION": "v27.0",
    "INSTAGRAM_ACCOUNT_TOKEN_ENCRYPTION_KEY": base64.b64encode(
        bytes(range(32))
    ).decode("ascii"),
}


class FakeResponse:
    def __init__(self, payload):
        self.body = json.dumps(payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self, _limit):
        return self.body


class InstagramOAuthTests(unittest.TestCase):
    def test_authorization_url_uses_business_configuration_and_state(self):
        url = begin_instagram_login("one-time-state", settings=SETTINGS)
        parsed = urlsplit(url)
        parameters = parse_qs(parsed.query)
        self.assertEqual(
            (parsed.scheme, parsed.netloc, parsed.path),
            ("https", "www.facebook.com", "/dialog/oauth"),
        )
        self.assertEqual(
            parameters["client_id"],
            [SETTINGS.app_id],
        )
        self.assertEqual(
            parameters["config_id"],
            [SETTINGS.config_id],
        )
        self.assertEqual(
            parameters["redirect_uri"],
            [SETTINGS.redirect_uri],
        )
        self.assertEqual(parameters["response_type"], ["code"])
        self.assertEqual(parameters["state"], ["one-time-state"])
        self.assertEqual(
            parameters["override_default_response_type"],
            ["true"],
        )
        self.assertEqual(parameters["display"], ["popup"])
        self.assertEqual(parameters["prompt"], ["login"])
        self.assertNotIn("scope", parameters)
        self.assertNotIn(SETTINGS.app_secret, url)
        self.assertNotIn("authorization_code", url)

    def test_authorization_url_rejects_invalid_state(self):
        for state in ("", "state\nvalue", "x" * 257):
            with self.subTest(state=state[:20]):
                with self.assertRaises(InstagramOAuthError):
                    begin_instagram_login(state, settings=SETTINGS)

    def test_code_exchange_uses_meta_graph_and_sanitizes_secrets(self):
        requests = []

        def fake_open(request):
            requests.append(request)
            return FakeResponse(
                {"access_token": "private-system-token", "token_type": "bearer"}
            )

        with patch.object(
            instagram_oauth,
            "_open_instagram_request",
            side_effect=fake_open,
        ):
            access_token = exchange_instagram_authorization_code(
                "private-auth-code",
                settings=SETTINGS,
            )

        self.assertEqual(access_token, "private-system-token")
        self.assertEqual(len(requests), 1)
        request = requests[0]
        parsed = urlsplit(request.full_url)
        self.assertEqual(parsed.scheme, "https")
        self.assertEqual(parsed.netloc, "graph.facebook.com")
        self.assertEqual(parsed.path, "/v27.0/oauth/access_token")
        self.assertEqual(request.method, "GET")
        query = parse_qs(parsed.query)
        self.assertEqual(query["client_id"], [SETTINGS.app_id])
        self.assertEqual(query["client_secret"], [SETTINGS.app_secret])
        self.assertEqual(query["redirect_uri"], [SETTINGS.redirect_uri])
        self.assertEqual(query["code"], ["private-auth-code"])

    def test_exchange_rejects_invalid_codes_and_token_payloads(self):
        for code in ("", "code\nvalue", "x" * 4097):
            with self.subTest(code_length=len(code)):
                with self.assertRaises(InstagramOAuthError):
                    exchange_instagram_authorization_code(
                        code,
                        settings=SETTINGS,
                    )

        for payload in (
            {},
            {"access_token": "token"},
            {"access_token": " token ", "token_type": "bearer"},
            {"access_token": "token\nvalue", "token_type": "bearer"},
            {"access_token": "token", "token_type": "mac"},
            {
                "access_token": "token",
                "token_type": "bearer",
                "expires_in": True,
            },
            {
                "access_token": "token",
                "token_type": "bearer",
                "expires_in": -1,
            },
        ):
            with self.subTest(payload=payload):
                with patch.object(
                    instagram_oauth,
                    "_open_instagram_request",
                    return_value=FakeResponse(payload),
                ):
                    with self.assertRaises(InstagramOAuthError):
                        exchange_instagram_authorization_code(
                            "valid-code",
                            settings=SETTINGS,
                        )

    def test_http_and_meta_errors_do_not_expose_sensitive_values(self):
        request_url = (
            "https://graph.facebook.com/v27.0/oauth/access_token?"
            "client_secret=private-secret&code=private-code"
        )
        failure = HTTPError(
            request_url,
            400,
            "private-token and private-code rejected",
            hdrs=None,
            fp=None,
        )
        with patch.object(
            instagram_oauth,
            "_open_instagram_request",
            side_effect=failure,
        ):
            with self.assertRaises(InstagramOAuthError) as raised:
                exchange_instagram_authorization_code(
                    "private-code",
                    settings=SETTINGS,
                )
        for sensitive in (
            "private-secret",
            "private-code",
            "private-token",
            "graph.facebook.com",
            "rejected",
        ):
            self.assertNotIn(sensitive, str(raised.exception))

        with patch.object(
            instagram_oauth,
            "_open_instagram_request",
            return_value=FakeResponse(
                {
                    "error": {
                        "message": "private-token rejected",
                        "access_token": "private-token",
                    }
                }
            ),
        ):
            with self.assertRaises(InstagramOAuthError) as meta_error:
                exchange_instagram_authorization_code(
                    "private-code",
                    settings=SETTINGS,
                )
        self.assertNotIn("private-token", str(meta_error.exception))
        self.assertNotIn("private-code", str(meta_error.exception))

    def test_token_verification_checks_app_system_user_and_required_scopes(self):
        now = datetime(2026, 12, 4, tzinfo=timezone.utc)
        expires_at = int((now + timedelta(hours=2)).timestamp())
        payload = {
            "data": {
                "app_id": SETTINGS.app_id,
                "type": "SYSTEM_USER",
                "is_valid": True,
                "expires_at": 0,
                "scopes": list(INSTAGRAM_REQUIRED_PERMISSIONS),
            }
        }
        requests = []

        def fake_open(request):
            requests.append(request)
            return FakeResponse(payload)

        with patch.object(
            instagram_oauth,
            "_open_instagram_request",
            side_effect=fake_open,
        ):
            verified = verify_instagram_access_token(
                "private-system-token",
                settings=SETTINGS,
                now=now,
            )

        self.assertEqual(verified.app_id, SETTINGS.app_id)
        self.assertEqual(
            verified.granted_permissions,
            tuple(sorted(INSTAGRAM_REQUIRED_PERMISSIONS)),
        )
        self.assertEqual(verified.token_expiry_kind, "never")
        self.assertIsNone(verified.token_expires_at)
        request = requests[0]
        parsed = urlsplit(request.full_url)
        self.assertEqual(parsed.netloc, "graph.facebook.com")
        self.assertEqual(parsed.path, "/v27.0/debug_token")
        query = parse_qs(parsed.query)
        self.assertEqual(query["input_token"], ["private-system-token"])
        self.assertEqual(
            query["access_token"],
            [SETTINGS.app_id + "|" + SETTINGS.app_secret],
        )

    def test_token_verification_accepts_only_explicit_finite_expiry(self):
        now = datetime(2026, 12, 4, tzinfo=timezone.utc)
        expiry = now + timedelta(hours=3)
        settings = InstagramOAuthSettings(
            app_id=SETTINGS.app_id,
            app_secret=SETTINGS.app_secret,
            config_id=SETTINGS.config_id,
            redirect_uri=SETTINGS.redirect_uri,
            graph_api_version=SETTINGS.graph_api_version,
            token_expiry_kind="finite",
        )
        payload = {
            "data": {
                "app_id": SETTINGS.app_id,
                "type": "SYSTEM_USER",
                "is_valid": True,
                "expires_at": int(expiry.timestamp()),
                "scopes": list(INSTAGRAM_REQUIRED_PERMISSIONS),
            }
        }
        with patch.object(
            instagram_oauth,
            "_open_instagram_request",
            return_value=FakeResponse(payload),
        ):
            verified = verify_instagram_access_token(
                "private-system-token",
                settings=settings,
                now=now,
            )
        self.assertEqual(verified.token_expiry_kind, "finite")
        self.assertEqual(verified.token_expires_at, expiry)

    def test_token_verification_fails_closed_for_invalid_or_incomplete_data(self):
        now = datetime(2026, 12, 4, tzinfo=timezone.utc)
        valid = {
            "app_id": SETTINGS.app_id,
            "type": "SYSTEM_USER",
            "is_valid": True,
            "expires_at": 0,
            "scopes": list(INSTAGRAM_REQUIRED_PERMISSIONS),
        }
        invalid_payloads = (
            {"data": {**valid, "is_valid": False}},
            {"data": {**valid, "type": "USER"}},
            {"data": {**valid, "type": None}},
            {"data": {**valid, "app_id": "987654321"}},
            {"data": {**valid, "scopes": ["instagram_basic"]}},
            {"data": {**valid, "scopes": None}},
            {"data": {**valid, "expires_at": None}},
            {"data": {**valid, "expires_at": True}},
            {"data": {**valid, "expires_at": -1}},
            {"data": {**valid, "expires_at": int(now.timestamp()) - 1}},
            {
                "data": {
                    key: value
                    for key, value in valid.items()
                    if key != "expires_at"
                }
            },
            {},
        )
        for payload in invalid_payloads:
            with self.subTest(payload=payload):
                with patch.object(
                    instagram_oauth,
                    "_open_instagram_request",
                    return_value=FakeResponse(payload),
                ):
                    with self.assertRaises(InstagramOAuthError):
                        verify_instagram_access_token(
                            "private-system-token",
                            settings=SETTINGS,
                            now=now,
                        )

    def test_client_business_id_discovery_validates_graph_response(self):
        requests = []

        def fake_open(request):
            requests.append(request)
            return FakeResponse({"client_business_id": "1234567890", "id": "app-user"})

        with patch.object(
            instagram_oauth,
            "_open_instagram_request",
            side_effect=fake_open,
        ):
            business_id = discover_instagram_client_business_id(
                "private-system-token",
                settings=SETTINGS,
            )
        self.assertEqual(business_id, "1234567890")
        request = requests[0]
        self.assertEqual(urlsplit(request.full_url).path, "/v27.0/me")
        self.assertEqual(
            parse_qs(urlsplit(request.full_url).query)["fields"],
            ["client_business_id"],
        )
        self.assertEqual(
            request.get_header("Authorization"),
            "Bearer private-system-token",
        )
        self.assertNotIn("private-system-token", request.full_url)

        for payload in (
            {},
            {"client_business_id": None},
            {"client_business_id": 123},
            {"client_business_id": "12x"},
            {"client_business_id": " 123"},
            {"client_business_id": "9" * 65},
        ):
            with self.subTest(payload=payload):
                with patch.object(
                    instagram_oauth,
                    "_open_instagram_request",
                    return_value=FakeResponse(payload),
                ):
                    with self.assertRaises(InstagramOAuthError):
                        discover_instagram_client_business_id(
                            "private-system-token",
                            settings=SETTINGS,
                        )

    def test_account_discovery_handles_multiple_pages_without_following_next_url(self):
        now = datetime(2026, 12, 4, tzinfo=timezone.utc)
        next_url = (
            "https://graph.facebook.com/v27.0/me/"
            "assigned_instagram_accounts?fields=id%2Cusername&after=cursor-1"
            "&access_token=untrusted-pagination-token"
        )
        payloads = [
            {"access_token": "private-system-token", "token_type": "bearer"},
            {
                "data": {
                    "app_id": SETTINGS.app_id,
                    "type": "SYSTEM_USER",
                    "is_valid": True,
                    "expires_at": 0,
                    "scopes": list(INSTAGRAM_REQUIRED_PERMISSIONS),
                }
            },
            {"client_business_id": "1234567890"},
            {
                "data": [{"id": "17841400000000001", "username": "business_one"}],
                "paging": {"next": next_url},
            },
            {
                "data": [{"id": "17841400000000002", "username": "creator_two"}],
                "paging": {},
            },
        ]
        requests = []

        def fake_open(request):
            requests.append(request)
            return FakeResponse(payloads.pop(0))

        with patch.object(
            instagram_oauth,
            "_open_instagram_request",
            side_effect=fake_open,
        ):
            result = complete_instagram_unified_login(
                "private-auth-code",
                settings=SETTINGS,
                now=now,
            )

        self.assertEqual(result.client_business_id, "1234567890")
        self.assertEqual(
            [account.instagram_user_id for account in result.accounts],
            ["17841400000000001", "17841400000000002"],
        )
        self.assertEqual(
            [account.username for account in result.accounts],
            ["business_one", "creator_two"],
        )
        self.assertEqual(
            result.granted_permissions,
            tuple(sorted(INSTAGRAM_REQUIRED_PERMISSIONS)),
        )
        self.assertEqual(result.token_expiry_kind, "never")
        self.assertIsNone(result.token_expires_at)
        self.assertNotIn("private-system-token", repr(result))
        self.assertNotIn(SETTINGS.app_secret, repr(result))
        self.assertEqual(len(requests), 5)

        first_account_request = requests[3]
        second_account_request = requests[4]
        self.assertEqual(
            urlsplit(first_account_request.full_url).path,
            "/v27.0/me/assigned_instagram_accounts",
        )
        self.assertEqual(
            parse_qs(urlsplit(first_account_request.full_url).query),
            {"fields": ["id,username"]},
        )
        self.assertEqual(
            first_account_request.get_header("Authorization"),
            "Bearer private-system-token",
        )
        second_query = parse_qs(urlsplit(second_account_request.full_url).query)
        self.assertEqual(second_query["after"], ["cursor-1"])
        self.assertNotIn("access_token", second_query)
        self.assertNotIn("untrusted-pagination-token", second_account_request.full_url)

    def test_account_discovery_rejects_malformed_and_duplicate_accounts(self):
        invalid_pages = (
            {"data": {}},
            {"data": [{"id": "account-1", "username": "valid"}]},
            {"data": [{"id": "123", "username": " invalid"}]},
            {"data": [{"id": "123", "username": "bad\nname"}]},
            {
                "data": [
                    {"id": "123", "username": "one"},
                    {"id": "123", "username": "two"},
                ]
            },
            {"data": [], "paging": []},
            {"data": [], "paging": {"next": "not-a-url"}},
        )
        for payload in invalid_pages:
            with self.subTest(payload=payload):
                with patch.object(
                    instagram_oauth,
                    "_open_instagram_request",
                    return_value=FakeResponse(payload),
                ):
                    with self.assertRaises(InstagramOAuthError):
                        discover_assigned_instagram_accounts(
                            "private-system-token",
                            settings=SETTINGS,
                        )

    def test_account_discovery_rejects_unsafe_pagination_urls(self):
        unsafe_urls = (
            "http://graph.facebook.com/v27.0/me/assigned_instagram_accounts?after=x",
            "https://evil.example/v27.0/me/assigned_instagram_accounts?after=x",
            "https://graph.facebook.com.evil.example/v27.0/me/"
            "assigned_instagram_accounts?after=x",
            "https://user@graph.facebook.com/v27.0/me/"
            "assigned_instagram_accounts?after=x",
            "https://graph.facebook.com/v26.0/me/"
            "assigned_instagram_accounts?after=x",
            "https://graph.facebook.com/v27.0/me/"
            "assigned_instagram_accounts/extra?after=x",
            "https://graph.facebook.com/v27.0/me/"
            "assigned_instagram_accounts?after=x#fragment",
            "https://graph.facebook.com/v27.0/me/"
            "assigned_instagram_accounts?after=x&after=y",
        )
        for next_url in unsafe_urls:
            with self.subTest(next_url=next_url):
                with patch.object(
                    instagram_oauth,
                    "_open_instagram_request",
                    return_value=FakeResponse(
                        {
                            "data": [{"id": "123", "username": "valid"}],
                            "paging": {"next": next_url},
                        }
                    ),
                ):
                    with self.assertRaises(InstagramOAuthError):
                        discover_assigned_instagram_accounts(
                            "private-system-token",
                            settings=SETTINGS,
                        )

    def test_account_discovery_rejects_repeated_cursor_and_page_overflow(self):
        repeated_cursor = (
            "https://graph.facebook.com/v27.0/me/"
            "assigned_instagram_accounts?after=same-cursor"
        )
        with patch.object(
            instagram_oauth,
            "_open_instagram_request",
            side_effect=[
                FakeResponse(
                    {
                        "data": [{"id": "123", "username": "first"}],
                        "paging": {"next": repeated_cursor},
                    }
                ),
                FakeResponse(
                    {
                        "data": [{"id": "456", "username": "second"}],
                        "paging": {"next": repeated_cursor},
                    }
                ),
            ],
        ):
            with self.assertRaises(InstagramOAuthError):
                discover_assigned_instagram_accounts(
                    "private-system-token",
                    settings=SETTINGS,
                )

        pages = []
        for page_number in range(instagram_oauth.MAX_INSTAGRAM_ACCOUNT_PAGES):
            next_url = (
                "https://graph.facebook.com/v27.0/me/"
                "assigned_instagram_accounts?after=cursor-{}".format(page_number)
            )
            pages.append(
                FakeResponse(
                    {
                        "data": [
                            {
                                "id": str(1000 + page_number),
                                "username": "account{}".format(page_number),
                            }
                        ],
                        "paging": {"next": next_url},
                    }
                )
            )
        with patch.object(
            instagram_oauth,
            "_open_instagram_request",
            side_effect=pages,
        ):
            with self.assertRaises(InstagramOAuthError):
                discover_assigned_instagram_accounts(
                    "private-system-token",
                    settings=SETTINGS,
                )

    def test_settings_require_unified_login_configuration_and_expiry_policy(self):
        with patch.dict(os.environ, TEST_ENV, clear=True):
            settings = get_instagram_oauth_settings()
        self.assertEqual(settings.config_id, SETTINGS.config_id)
        self.assertEqual(settings.token_expiry_kind, "never")

        for name, value in (
            ("INSTAGRAM_UNIFIED_LOGIN_CONFIG_ID", "bad-id"),
            ("INSTAGRAM_UNIFIED_LOGIN_REDIRECT_URI", "http://example.test/callback"),
            ("INSTAGRAM_UNIFIED_LOGIN_TOKEN_EXPIRY_KIND", ""),
            ("INSTAGRAM_GRAPH_API_VERSION", "v26.0"),
        ):
            environment = dict(TEST_ENV)
            environment[name] = value
            with self.subTest(name=name):
                with patch.dict(os.environ, environment, clear=True):
                    with self.assertRaises(InstagramOAuthError):
                        get_instagram_oauth_settings()

    def test_legacy_main_completion_entry_point_is_fail_closed(self):
        with patch.object(instagram_oauth, "_open_instagram_request") as open_request:
            with self.assertRaises(InstagramOAuthError) as raised:
                complete_instagram_authorization(
                    "private-auth-code",
                    settings=SETTINGS,
                )
        open_request.assert_not_called()
        self.assertEqual(raised.exception.status_code, 503)
        self.assertNotIn("private-auth-code", str(raised.exception))
        self.assertNotIn(SETTINGS.app_secret, str(raised.exception))


if __name__ == "__main__":
    unittest.main()
