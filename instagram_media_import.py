"""Download only from pinned public Meta CDN addresses. No credentials or cookies."""
import http.client
import ipaddress
import os
from pathlib import Path
import re
import socket
import ssl
import subprocess
import tempfile
import time
from urllib.parse import urljoin, urlsplit

from fastapi import HTTPException, UploadFile
from starlette.datastructures import Headers

import media_storage as storage
import reel_compatibility as reels
from instagram_media_discovery import SyncError
from media_executables import MediaExecutableUnavailable, resolve_media_executable
from media_resource_limits import media_import_slot


LIMITS = {"image": storage.MAX_IMAGE_BYTES, "video": storage.MAX_VIDEO_BYTES, "reel": storage.MAX_REEL_BYTES}
CDN = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+(?:cdninstagram\.com|fbcdn\.net)")


def _target(url):
    if (not isinstance(url, str) or len(url) > 8192 or not url.isascii() or "\\" in url
            or any(ord(c) <= 32 or ord(c) == 127 for c in url)):
        raise SyncError("unsafe_url")
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        if (parts.scheme != "https" or not CDN.fullmatch(host) or parts.fragment
                or parts.netloc.lower() not in (host, host + ":443")):
            raise SyncError("unsafe_url")
    except ValueError:
        raise SyncError("unsafe_url") from None
    return host, (parts.path or "/") + ("?" + parts.query if parts.query else "")


class _PinnedHTTPS(http.client.HTTPSConnection):
    def connect(self):
        # Resolve exactly once. Connect to the validated sockaddr while retaining
        # hostname-based TLS certificate verification, SNI and HTTP Host.
        answers = socket.getaddrinfo(self.host, 443, type=socket.SOCK_STREAM)
        if not answers:
            raise SyncError("dns_failure", True)
        for family, _, _, _, address in answers:
            ip = ipaddress.ip_address(address[0])
            if (family not in (socket.AF_INET, socket.AF_INET6) or not ip.is_global
                    or ip.is_multicast or ip.is_reserved or ip.is_loopback or ip.is_link_local
                    or (ip.version == 6 and (ip.ipv4_mapped or ip.sixtofour or ip.teredo))):
                raise SyncError("unsafe_address")
        family, kind, proto, _, address = answers[0]
        raw = socket.socket(family, kind, proto)
        try:
            raw.settimeout(self.timeout)
            raw.connect(address)
            self.sock = self._context.wrap_socket(raw, server_hostname=self.host)
        finally:
            raw.close()


def _stream(response, output, limit, deadline):
    length = response.getheader("Content-Length")
    if response.getheader("Content-Encoding", "identity").lower() != "identity":
        raise SyncError("encoded_body")
    if length is not None and (not re.fullmatch(r"[0-9]{1,12}", length) or int(length) > limit
                               or response.getheader("Transfer-Encoding")):
        raise SyncError("invalid_size")
    total = 0
    while True:
        if time.monotonic() > deadline:
            raise SyncError("download_timeout", True)
        chunk = response.read1(min(65536, limit - total + 1))
        if not chunk:
            break
        total += len(chunk)
        if total > limit:
            raise SyncError("invalid_size")
        output.write(chunk)
    if not total or (length is not None and total != int(length)):
        raise SyncError("incomplete_download", True)
    output.seek(0)


def _download(url, output, kind):
    deadline = time.monotonic() + 90
    for hop in range(4):
        host, path = _target(url)
        conn = _PinnedHTTPS(host, timeout=10, context=ssl.create_default_context())
        try:
            conn.request("GET", path, headers={"Accept-Encoding": "identity"})
            response = conn.getresponse()
            if response.status in (301, 302, 303, 307, 308):
                location = response.getheader("Location")
                if hop == 3 or not location or location.strip() != location:
                    raise SyncError("invalid_redirect")
                url = urljoin(url, location)
                continue
            if response.status != 200:
                raise SyncError("download_rejected", response.status in (403, 408, 429) or response.status >= 500)
            _stream(response, output, LIMITS[kind], deadline)
            return
        finally:
            conn.close()


def _run_decode(executable, path, suffix):
    demux = (['-f', 'mov', '-enable_drefs', '0'] if suffix in ('.mp4', '.mov', '.m4v') else [])
    try:
        subprocess.run([executable, '-nostdin', '-v', 'error', '-xerror', '-abort_on', 'empty_output',
                    '-protocol_whitelist', 'file', '-max_alloc', '134217728', '-max_pixels', '25000000',
                    '-threads', '2', *demux, '-i', str(path), '-map', '0:v:0', '-map', '0:a?',
                    '-f', 'null', '-'], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL, timeout=60, check=True,
                   env={k: os.environ[k] for k in ('SystemRoot', 'WINDIR', 'PATH') if k in os.environ})
    except (FileNotFoundError, PermissionError):
        raise MediaExecutableUnavailable('ffmpeg cannot be executed.') from None


def _profile_ok(info, kind, stream):
    if kind == 'reel':
        try:
            reels.validate_profile(info, stream)
        except ValueError:
            return False
        return True
    tracks = info['streams']
    videos = [t for t in tracks if t['codec_type'] == 'video']
    if len(videos) != 1:
        raise ValueError('video_track_layout')
    video = videos[0]
    return (video['codec_name'] == 'h264' and 0 < float(info['format']['duration']) <= 14400
            and all(t is video or (t['codec_type'] == 'audio' and t['codec_name'] == 'aac') for t in tracks))


def _normalize(path, output, kind, info, limit, ffmpeg):
    tracks = info['streams']
    videos = [t for t in tracks if t['codec_type'] == 'video']
    audios = [t for t in tracks if t['codec_type'] == 'audio']
    duration = float(info['format']['duration'])
    if (len(videos) != 1 or (kind == 'reel' and len(audios) > 1)
            or not 0 < duration <= (90 if kind == 'reel' else 14400)):
        raise ValueError('ineligible_duration_or_tracks')
    video = videos[0]
    width, height = int(video['width']), int(video['height'])
    if width <= 0 or height <= 0 or width * height > 25_000_000:
        raise ValueError('ineligible_dimensions')
    command = [ffmpeg, '-nostdin', '-y', '-v', 'error', '-xerror', '-protocol_whitelist', 'file',
               '-max_alloc', '134217728', '-max_pixels', '25000000', '-threads', '2',
               '-filter_threads', '1', '-f', 'mov',
               '-enable_drefs', '0', '-i', str(path), '-map', '0:v:0', '-map', '0:a?', '-sn', '-dn']
    if kind == 'reel':
        vf = ('scale=1080:1920:force_original_aspect_ratio=decrease:force_divisible_by=2,'
              'pad=1080:1920:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=30')
        command += ['-vf', vf, '-fps_mode', 'cfr', '-c:v', 'libx264', '-preset', 'medium',
                    '-crf', '18', '-pix_fmt', 'yuv420p', '-g', '60', '-keyint_min', '60',
                    '-sc_threshold', '0', '-x264-params', 'keyint=60:min-keyint=60:scenecut=0:open-gop=0']
    else:
        command += ['-vf', 'scale=trunc(iw*sar/2)*2:trunc(ih/2)*2,setsar=1',
                    '-c:v', 'libx264', '-preset', 'medium', '-crf', '18', '-pix_fmt', 'yuv420p']
    if audios:
        command += ['-c:a', 'aac', '-profile:a', 'aac_low', '-ac', '2', '-ar', '48000', '-b:a', '192k']
    command += ['-t', format(duration, '.6f'), '-fs', str(limit), '-movflags', '+faststart', str(output)]
    try:
        subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                   timeout=300 if kind == 'reel' else 600, check=True,
                   env={k: os.environ[k] for k in ('SystemRoot', 'WINDIR', 'PATH') if k in os.environ})
    except (FileNotFoundError, PermissionError):
        raise MediaExecutableUnavailable('ffmpeg cannot be executed.') from None
    if not output.is_file() or not 0 < output.stat().st_size <= limit:
        raise ValueError('normalized_size')


def _validate(stream, kind, path):
    detected, suffix, mime = storage._media_type_from_signature(stream.read(64))
    stream.seek(0)
    if detected != ("image" if kind == "image" else "video"):
        raise SyncError("format_mismatch")
    try:
        executable = resolve_media_executable('ffmpeg')
    except MediaExecutableUnavailable:
        raise SyncError('decoder_unavailable', True) from None
    if kind != "image":
        try:
            info = reels._probe(stream)
        except MediaExecutableUnavailable:
            raise SyncError('decoder_unavailable', True) from None
        stream.seek(0)
        _run_decode(executable, path, suffix)
        stream.seek(0)
        return suffix, mime, info
    demux = (["-f", "image2pipe", "-c:v", "mjpeg" if suffix == ".jpg" else "png"])
    try:
        subprocess.run([executable, "-nostdin", "-v", "error", "-xerror", "-abort_on", "empty_output",
                    "-protocol_whitelist", "file", "-max_alloc", "134217728", "-max_pixels", "25000000",
                    "-threads", "2", *demux, "-i", str(path), "-map", "0:v:0", "-f", "null", "-"],
                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                   timeout=60, check=True,
                   env={k: os.environ[k] for k in ("SystemRoot", "WINDIR", "PATH") if k in os.environ})
    except (FileNotFoundError, PermissionError):
        raise SyncError('decoder_unavailable', True) from None
    stream.seek(0)
    return suffix, mime, None


def import_media(url, kind):
    try:
        with media_import_slot():
            return _import_media(url, kind)
    except HTTPException:
        raise SyncError("media_import_busy", True, 1) from None


def _import_media(url, kind):
    if not url:
        raise SyncError("media_unavailable")
    try:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "source"
            with path.open("wb") as output:
                _download(url, output, kind)
            with path.open("rb") as stream:
                suffix, mime, info = _validate(stream, kind, path)
                if kind != 'image' and not _profile_ok(info, kind, stream):
                    stream.close()
                    ffmpeg = resolve_media_executable('ffmpeg')
                    converted = Path(directory) / 'normalized.mp4'
                    _normalize(path, converted, kind, info, LIMITS[kind], ffmpeg)
                    path = converted
                    with path.open('rb') as normalized:
                        suffix, mime, checked = _validate(normalized, kind, path)
                        if not _profile_ok(checked, kind, normalized):
                            raise ValueError('normalized_profile')
                    suffix, mime = '.mp4', 'video/mp4'
                    stream = path.open('rb')
                else:
                    stream.seek(0)
                try:
                    upload = UploadFile(stream, filename="source" + suffix, headers=Headers({"content-type": mime}))
                    return storage.save_uploaded_media(upload, kind)
                finally:
                    stream.close()
    except MediaExecutableUnavailable:
        raise SyncError('decoder_unavailable', True) from None
    except (OSError, http.client.HTTPException, subprocess.TimeoutExpired,
            storage.MediaStorageConfigurationError, HTTPException):
        raise SyncError("import_unavailable", True) from None
    except (storage.MediaUploadError, ValueError, KeyError, IndexError, TypeError, ArithmeticError,
            subprocess.CalledProcessError):
        raise SyncError("unsupported_format") from None
