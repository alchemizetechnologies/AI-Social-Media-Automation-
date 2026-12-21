"""Opt-in local synthetic fixture. Does not use application storage or a database."""
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import reel_compatibility as reels


@unittest.skipUnless(os.getenv("RUN_LOCAL_REEL_PROBE") == "1", "Requires local FFmpeg and FFprobe")
class LocalProbeTests(unittest.TestCase):
    def inspect(self, size, duration):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "synthetic.mp4"
            subprocess.run([shutil.which("ffmpeg"), "-nostdin", "-v", "error", "-f", "lavfi",
                            "-i", f"testsrc2=size={size}:rate=30", "-t", str(duration), "-an",
                            "-c:v", "libx264", "-preset", "veryfast", "-threads", "2",
                            "-pix_fmt", "yuv420p", "-g", "60", "-sc_threshold", "0", str(path)],
                           timeout=45, check=True)
            with path.open("rb") as stream:
                data = reels._probe(stream)
                reels.validate_profile(data, stream)

    def test_valid_vertical(self):
        self.inspect("540x960", 4)

    def test_horizontal(self):
        with self.assertRaises(ValueError):
            self.inspect("960x540", 4)

    def test_short(self):
        with self.assertRaises(ValueError):
            self.inspect("540x960", 2)
