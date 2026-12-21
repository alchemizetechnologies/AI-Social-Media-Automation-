import os
import subprocess
import sys
import unittest
from unittest.mock import patch
from tests.test_security_login_load import LoginLoadPostgresTests
from facebook_oauth import begin_facebook_login


class LoginLoadActivationTests(unittest.TestCase):
    def test_runner_flags_activate_postgres_login_class_without_running_db(self):
        env = os.environ.copy()
        env.update(
            RUN_SECURITY_LOAD_TESTS="1",
            SECURITY_LOAD_TESTS="1",
            PYTHON_DOTENV_DISABLED="1",
            DATABASE_URL="sqlite:///:memory:",
        )
        result = subprocess.run(
            [sys.executable, "-c", (
                "from tests.test_security_login_load import LoginLoadPostgresTests as C; "
                "print(getattr(C, '__unittest_skip__', False))"
            )],
            cwd=os.getcwd(), env=env, capture_output=True, text=True, check=True,
        )
        self.assertEqual(result.stdout.strip(), "False")

    def test_batch_subject_matching_excludes_baseline_and_prior_batches(self):
        subjects = set()
        states = set()
        with patch.dict(os.environ, {
            "BACKEND_SESSION_SIGNING_KEY": "offline-login-load-key-32-bytes-min",
            "FACEBOOK_APP_ID": "login-load-app", "FACEBOOK_APP_SECRET": "secret",
            "FACEBOOK_GRAPH_API_VERSION": "v27.0",
            "FACEBOOK_OAUTH_REDIRECT_URI": "https://testserver/auth/facebook/callback",
        }):
            for count in (10, 25, 50, 100):
                batch = LoginLoadPostgresTests._batch_subjects(count, os.urandom(8).hex())
                self.assertFalse(subjects & batch)
                subjects.update(batch)
                states.add(begin_facebook_login()[1])
        first = LoginLoadPostgresTests._batch_subjects(10, "first")
        second = LoginLoadPostgresTests._batch_subjects(25, "second")
        baseline = {"facebook:login-load-app:baseline"}
        self.assertEqual(len(subjects), 185)
        self.assertEqual(len(states), 4)
        self.assertEqual(len(first), 10)
        self.assertEqual(len(second), 25)
        self.assertFalse(first & baseline)
        self.assertEqual(first, LoginLoadPostgresTests._batch_subjects(10, "first"))
