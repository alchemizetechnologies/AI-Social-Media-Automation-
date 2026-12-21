import json
import subprocess
import tempfile
import threading
import time
import unittest
import shutil
import psutil
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
START = ROOT / "scripts" / "start-backend.ps1"
STOP = ROOT / "scripts" / "stop-backend.ps1"
STATUS = ROOT / "scripts" / "status-backend.ps1"


def run_script(path, runtime, *args, timeout=15):
    return subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(path),
         "-RuntimePath", str(runtime), *args],
        cwd=ROOT, capture_output=True, text=True, timeout=timeout,
    )


class BackendSupervisorTests(unittest.TestCase):
    @staticmethod
    def cleanup_runtime(directory):
        deadline=time.time()+15
        last=None
        while time.time() < deadline:
            try:
                shutil.rmtree(directory)
                return
            except PermissionError as exc:
                last=exc; time.sleep(.5)
        raise AssertionError(f"persistent test log lock after 15 seconds: {last}")

    @staticmethod
    def assert_exited(state):
        for item in state:
            try:
                p=psutil.Process(item["pid"])
                raise AssertionError(f"owned process still running: {item['pid']}")
            except psutil.NoSuchProcess:
                pass

    def test_three_complete_cycles_and_cleanup(self):
        with tempfile.TemporaryDirectory() as directory:
            runtime = Path(directory)
            for _ in range(3):
                started = run_script(START, runtime, "-TestMode", "-SkipHealthCheck")
                self.assertEqual(started.returncode, 0, started.stderr)
                state = json.loads((runtime / "backend-processes.json").read_text())
                self.assertEqual(len(state), 2)
                status = run_script(STATUS, runtime)
                self.assertIn("dummy-api", status.stdout)
                stopped = run_script(STOP, runtime)
                self.assertEqual(stopped.returncode, 0, stopped.stderr)
                self.assert_exited(state)
                self.assertFalse((runtime / "backend-processes.json").exists())

    def test_duplicate_and_concurrent_startup_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            runtime = Path(directory)
            first = run_script(START, runtime, "-TestMode", "-SkipHealthCheck")
            self.assertEqual(first.returncode, 0, first.stderr)
            duplicate = run_script(START, runtime, "-TestMode", "-SkipHealthCheck")
            self.assertNotEqual(duplicate.returncode, 0)
            results = []
            barrier = threading.Barrier(3)
            def attempt():
                barrier.wait()
                results.append(run_script(START, runtime, "-TestMode", "-SkipHealthCheck"))
            threads = [threading.Thread(target=attempt) for _ in range(2)]
            for thread in threads: thread.start()
            barrier.wait()
            for thread in threads: thread.join(timeout=20)
            self.assertEqual(sum(result.returncode == 0 for result in results), 0)
            state = json.loads((runtime / "backend-processes.json").read_text())
            self.assertEqual(len(state), 2)
            run_script(STOP, runtime)
            self.assert_exited(state)

    def test_health_failure_rolls_back_started_processes(self):
        with tempfile.TemporaryDirectory() as directory:
            runtime = Path(directory)
            failed = run_script(START, runtime, "-TestMode", timeout=10)
            self.assertNotEqual(failed.returncode, 0)
            self.assertFalse((runtime / "backend-processes.json").exists())
            self.assertFalse((runtime / "startup.lock").exists())
            time.sleep(.25)
            status = run_script(STATUS, runtime)
            self.assertNotIn("dummy-api", status.stdout)
