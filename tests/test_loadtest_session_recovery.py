import os, unittest
from unittest.mock import patch
from scripts.recover_loadtest_sessions import validate_environment

class SessionRecoverySafetyTests(unittest.TestCase):
    def setUp(self):
        self.env={"PYTHON_DOTENV_DISABLED":"1","POSTGRES_USER":"loadtest_runtime","POSTGRES_PASSWORD":"x","POSTGRES_HOST":"127.0.0.1","POSTGRES_PORT":"55432","POSTGRES_DB":"socialmedia_load_test","BACKEND_SESSION_SIGNING_KEY":"offline-loadtest-signing-key-32-bytes-min","LOADTEST_META_BLOCK":"1","LOADTEST_WORKERS_DISABLED":"1"}
    def test_valid_environment(self):
        with patch.dict(os.environ,self.env,clear=False): validate_environment()
    def test_wrong_database_rejected(self):
        e=dict(self.env,POSTGRES_DB="socialmedia");
        with patch.dict(os.environ,e,clear=False),self.assertRaises(RuntimeError): validate_environment()
    def test_wrong_role_rejected(self):
        e=dict(self.env,POSTGRES_USER="postgres");
        with patch.dict(os.environ,e,clear=False),self.assertRaises(RuntimeError): validate_environment()
    def test_missing_key_rejected(self):
        e=dict(self.env,BACKEND_SESSION_SIGNING_KEY="");
        with patch.dict(os.environ,e,clear=False),self.assertRaises(RuntimeError): validate_environment()
    def test_no_production_fallback(self):
        e=dict(self.env,POSTGRES_PORT="5432");
        with patch.dict(os.environ,e,clear=False),self.assertRaises(RuntimeError): validate_environment()

if __name__ == "__main__": unittest.main()
