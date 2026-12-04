import logging
import unittest

from facebook_video_delivery import SensitiveRequestTargetAccessLogFilter


CALLBACK_PATHS = (
    "/auth/facebook/callback",
    "/integrations/facebook/callback",
    "/integrations/instagram/callback",
)


class SensitiveAccessLogFilterTests(unittest.TestCase):
    def setUp(self):
        self.access_log_filter = SensitiveRequestTargetAccessLogFilter()

    def format_access_record(self, request_target, status):
        record = logging.LogRecord(
            "uvicorn.access",
            logging.INFO,
            "",
            0,
            '%s - "%s %s HTTP/%s" %d',
            ("127.0.0.1", "GET", request_target, "1.1", status),
            None,
        )
        self.access_log_filter.filter(record)
        return record.getMessage()

    def test_sensitive_filter_is_installed_on_uvicorn_access_logger(self):
        access_logger = logging.getLogger("uvicorn.access")

        self.assertTrue(
            any(
                isinstance(item, SensitiveRequestTargetAccessLogFilter)
                for item in access_logger.filters
            )
        )

    def test_uvicorn_access_logger_redacts_pre_handler_callback_requests(self):
        authorization_code = "pre-handler-authorization-code"
        oauth_state = "pre-handler-oauth-state"
        access_logger = logging.getLogger("uvicorn.access")
        with self.assertLogs(access_logger, level="INFO") as logs:
            access_logger.info(
                '%s - "%s %s HTTP/%s" %d',
                "127.0.0.1",
                "GET",
                "/integrations/instagram/callback?code={}&state={}".format(
                    authorization_code,
                    oauth_state,
                ),
                "1.1",
                401,
            )

        message = "\n".join(logs.output)
        self.assertNotIn(authorization_code, message)
        self.assertNotIn(oauth_state, message)
        self.assertIn("/integrations/instagram/callback", message)

    def test_oauth_callback_queries_are_redacted_for_success_and_error_statuses(self):
        cases = (
            (200, "code=authorization-code-secret&state=state-secret"),
            (401, "code=unauthorized-code-secret&state=unauthorized-state"),
            (
                400,
                "code=first-code&code=second-code&state=malformed-state"
                "&error_description=private-error",
            ),
        )
        for path in CALLBACK_PATHS:
            for status, query in cases:
                with self.subTest(path=path, status=status):
                    message = self.format_access_record(
                        path + "?" + query,
                        status,
                    )
                    self.assertIn(path, message)
                    self.assertNotIn("?", message)
                    for sensitive in (
                        "authorization-code-secret",
                        "unauthorized-code-secret",
                        "first-code",
                        "second-code",
                        "state-secret",
                        "unauthorized-state",
                        "malformed-state",
                        "private-error",
                    ):
                        self.assertNotIn(sensitive, message)

    def test_sensitive_oauth_parameters_are_redacted_outside_callback_paths(self):
        message = self.format_access_record(
            "/unrelated/path?state=private-state&view=summary",
            400,
        )

        self.assertIn("/unrelated/path", message)
        self.assertNotIn("private-state", message)
        self.assertNotIn("view=summary", message)

    def test_non_sensitive_query_strings_remain_available_in_access_logs(self):
        message = self.format_access_record("/health?page=2", 200)

        self.assertIn("/health?page=2", message)


if __name__ == "__main__":
    unittest.main()
