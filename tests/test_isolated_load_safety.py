import os
import unittest
from unittest.mock import patch

from scripts.loadtest_http import IsolationError, validate_environment
from scripts import loadtest_meta_block

class IsolatedLoadSafetyTests(unittest.TestCase):
    def setUp(self):
        self.env = {
            "LOADTEST_DATABASE_URL": "postgresql+psycopg://loadtest@127.0.0.1:55432/socialmedia_load_test",
            "LOADTEST_API_BASE_URL": "http://127.0.0.1:8001",
            "LOADTEST_META_BLOCK": "1", "LOADTEST_WORKERS_DISABLED": "1",
            "LOADTEST_DB_POOL_SIZE": "5", "LOADTEST_DB_MAX_OVERFLOW": "2",
            "BACKEND_SESSION_SIGNING_KEY": "offline-loadtest-signing-key-32-bytes-min",
            "POSTGRES_USER": "loadtest_runtime", "POSTGRES_PASSWORD": "offline-only",
        }
    def test_valid_isolation(self):
        with patch.dict(os.environ, self.env, clear=False): validate_environment()
    def test_missing_runtime_credentials_rejected(self):
        env=dict(self.env); env["POSTGRES_USER"]="loadtest_runtime"; env["POSTGRES_PASSWORD"]=""
        with patch.dict(os.environ, env, clear=False), self.assertRaises(IsolationError): validate_environment()
    def test_session_file_is_ignored(self):
        self.assertIn(".loadtest-*", open(".gitignore", encoding="utf-8").read())
    def test_signing_key_required_by_preparation_contract(self):
        self.assertTrue("BACKEND_SESSION_SIGNING_KEY" in open("scripts/prepare_loadtest_sessions.py", encoding="utf-8").read())
    def test_original_database_rejected(self):
        env=dict(self.env); env["LOADTEST_DATABASE_URL"] += "_bad"
        with patch.dict(os.environ, env, clear=False), self.assertRaises(IsolationError): validate_environment()
    def test_wrong_port_rejected(self):
        env=dict(self.env); env["LOADTEST_DATABASE_URL"] = env["LOADTEST_DATABASE_URL"].replace("55432", "5432")
        with patch.dict(os.environ, env, clear=False), self.assertRaises(IsolationError): validate_environment()
    def test_meta_block_and_workers_required(self):
        for key in ("LOADTEST_META_BLOCK", "LOADTEST_WORKERS_DISABLED"):
            env=dict(self.env); env[key]="0"
            with patch.dict(os.environ, env, clear=False), self.assertRaises(IsolationError): validate_environment()
    def test_pool_configuration_required(self):
        env=dict(self.env); env["LOADTEST_DB_POOL_SIZE"]="10"
        with patch.dict(os.environ, env, clear=False), self.assertRaises(IsolationError): validate_environment()
    def test_meta_network_guard_rejects_meta_hosts(self):
        with self.assertRaises(OSError): loadtest_meta_block.guarded_getaddrinfo("graph.facebook.com", 443)

if __name__ == "__main__": unittest.main()
