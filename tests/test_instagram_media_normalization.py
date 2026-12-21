"""Local synthetic coverage for Instagram video normalization (no remote calls)."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import instagram_media_import as media
import reel_compatibility as reels
from media_executables import resolve_media_executable


def _tools_available():
    try:
        resolve_media_executable('ffmpeg')
        resolve_media_executable('ffprobe')
        return True
    except Exception:
        return False


@unittest.skipUnless(os.getenv('RUN_LOCAL_REEL_PROBE') == '1' and _tools_available(),
                     'Set RUN_LOCAL_REEL_PROBE=1 and configure FFmpeg/FFprobe paths.')
class InstagramNormalizationTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name)
        self.ffmpeg = resolve_media_executable('ffmpeg')

    def make_source(self, path, compatible, kind='reel'):
        size, fps, gop = (('540x960', '30', '60') if compatible else ('720x1280', '24', '48'))
        video_codec = 'libx264' if compatible or kind == 'reel' else 'mpeg4'
        command = [self.ffmpeg, '-nostdin', '-y', '-v', 'error', '-f', 'lavfi', '-i',
                   f'testsrc2=size={size}:rate={fps}', '-f', 'lavfi', '-i',
                   'sine=frequency=440:sample_rate=44100', '-t', '4', '-c:v', video_codec,
                   '-threads', '2', '-pix_fmt', 'yuv420p', '-g', gop, '-keyint_min', gop,
                   '-sc_threshold', '0', '-c:a', 'aac', '-profile:a', 'aac_low', '-ac',
                   ('2' if compatible else '1'), '-ar', ('48000' if compatible else '44100'),
                   '-b:a', ('192k' if compatible else '64k'), '-movflags', '+faststart', str(path)]
        subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.PIPE, timeout=60, check=True)

    def import_source(self, source, kind):
        with patch.dict(os.environ, {'MEDIA_STORAGE_DIR': str(self.root / 'stored'),
                                    'PUBLIC_MEDIA_BASE_URL': 'https://media.example.org'}):
            def download(_url, output, _kind):
                with source.open('rb') as incoming:
                    shutil.copyfileobj(incoming, output)
                output.seek(0)
            with patch.object(media, '_download', side_effect=download):
                return media.import_media('https://scontent.cdninstagram.com/video.mp4', kind)

    def test_incompatible_reel_is_normalized_and_revalidated_with_audio(self):
        source = self.root / 'incompatible.mp4'
        self.make_source(source, compatible=False)
        saved = self.import_source(source, 'reel')
        stored = self.root / 'stored' / saved['filename']
        with stored.open('rb') as stream:
            info = reels._probe(stream)
            reels.validate_profile(info, stream)
        video = next(t for t in info['streams'] if t['codec_type'] == 'video')
        audio = next(t for t in info['streams'] if t['codec_type'] == 'audio')
        self.assertEqual((video['width'], video['height']), (1080, 1920))
        self.assertEqual(video['avg_frame_rate'], '30/1')
        self.assertEqual(audio['codec_name'], 'aac')
        self.assertEqual(audio['profile'], 'LC')
        self.assertEqual((audio['channels'], audio['sample_rate']), (2, '48000'))
        self.assertGreaterEqual(int(audio['bit_rate']), 128000)
        self.assertAlmostEqual(float(info['format']['duration']), 4, delta=.15)

    def test_compatible_reel_is_preserved_without_transcoding(self):
        source = self.root / 'compatible.mp4'
        self.make_source(source, compatible=True)
        before = source.read_bytes()
        with patch.object(media, '_normalize', wraps=media._normalize) as normalize:
            saved = self.import_source(source, 'reel')
        normalize.assert_not_called()
        stored = self.root / 'stored' / saved['filename']
        self.assertEqual(stored.read_bytes(), before)

    def test_incompatible_regular_video_is_normalized_and_keeps_audio(self):
        source = self.root / 'incompatible-video.mp4'
        self.make_source(source, compatible=False, kind='video')
        saved = self.import_source(source, 'video')
        with (self.root / 'stored' / saved['filename']).open('rb') as stream:
            info = reels._probe(stream)
        video = next(t for t in info['streams'] if t['codec_type'] == 'video')
        audio = next(t for t in info['streams'] if t['codec_type'] == 'audio')
        self.assertEqual(video['codec_name'], 'h264')
        self.assertEqual((video['width'], video['height']), (720, 1280))
        self.assertEqual(audio['codec_name'], 'aac')
        self.assertAlmostEqual(float(info['format']['duration']), 4, delta=.15)


if __name__ == '__main__':
    unittest.main()
