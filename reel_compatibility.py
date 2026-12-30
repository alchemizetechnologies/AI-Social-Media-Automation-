"""Conservative shared MP4 profile for groups targeting Facebook Reels."""
import json
import os
import re
import shutil
import subprocess
import tempfile
from fractions import Fraction
from pathlib import Path

from fastapi import HTTPException

from facebook_video_delivery import (
    FacebookVideoDeliveryConfigurationError, FacebookVideoDeliveryFileError,
    VideoSnapshotCapacityError, open_verified_video_snapshot,
)
from media_storage import MAX_REEL_BYTES, SUPPORTED_MP4_BRANDS, MediaStorageConfigurationError
from media_executables import MediaExecutableUnavailable, resolve_media_executable
from media_resource_limits import media_inspection_slot


def _require(condition, rule="profile"):
    if not condition:
        raise ValueError(f"Unsupported Reel: {rule}")


def _probe(stream):
    # A seekable input is needed for MP4s with a trailing moov box. Restrict
    # the demuxer and protocols, disable external data references and cap reads.
    executable = resolve_media_executable("ffprobe")
    with tempfile.TemporaryDirectory() as directory:
        source = Path(directory) / "reel.mp4"
        with source.open("wb") as output:
            shutil.copyfileobj(stream, output)
        result = subprocess.run([
            executable, "-v", "error", "-protocol_whitelist", "file", "-f", "mov",
            "-enable_drefs", "0", "-max_alloc", "67108864", "-read_intervals", "%+#12000",
            "-show_packets", "-show_entries",
            "format=duration:format_tags=major_brand:"
            "stream=index,codec_type,codec_name,codec_tag_string,width,height,pix_fmt,field_order,sample_aspect_ratio,"
            "r_frame_rate,avg_frame_rate,time_base,duration,nb_frames,nal_length_size,"
            "profile,channels,sample_rate,bit_rate:stream_side_data=rotation:"
            "packet=stream_index,pts,pos,size,flags",
            "-of", "json", str(source),
        ], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
           env={k: os.environ[k] for k in ("SystemRoot", "WINDIR", "PATH") if k in os.environ},
           timeout=20, check=True)
    return json.loads(result.stdout)


def _idr(stream, packet, prefix):
    """Require an H.264 decoder reset at each GOP, not just a keyframe flag."""
    remaining = int(packet["size"])
    _require(0 < remaining <= MAX_REEL_BYTES and 1 <= prefix <= 4)
    stream.seek(int(packet["pos"]))
    for _ in range(64):
        _require(remaining > prefix)
        size = int.from_bytes(stream.read(prefix), "big")
        _require(0 < size <= remaining - prefix)
        kind = stream.read(1)[0] & 31
        if 1 <= kind <= 5:
            return kind == 5
        stream.seek(size - 1, 1)
        remaining -= prefix + size
    return False


def validate_profile(info, stream):
    fmt = info["format"]
    _require(fmt["tags"]["major_brand"].encode("ascii") in SUPPORTED_MP4_BRANDS, "mp4_brand")
    _require(3 <= Fraction(fmt["duration"]) <= 90, "duration")
    tracks = info["streams"]
    video, = [t for t in tracks if t["codec_type"] == "video"]
    audio = [t for t in tracks if t["codec_type"] == "audio"]
    _require(len(tracks) == 1 + len(audio) and len(audio) <= 1, "track_layout")
    if audio:
        a = audio[0]
        _require(a["codec_name"] == "aac" and a["profile"] == "LC" and a["channels"] == 2
                 and int(a["sample_rate"]) == 48000 and int(a["bit_rate"]) >= 128000, "audio_profile")
    w, h = video["width"], video["height"]
    _require(540 <= w <= 1920 and h >= 960 and w * 16 == h * 9 and w % 2 == h % 2 == 0,
             "portrait_dimensions")
    _require(video["codec_name"] == "h264" and video["codec_tag_string"] in ("avc1", "avc3")
             and video["pix_fmt"] == "yuv420p"
             and video["field_order"] == "progressive"
             and video.get("sample_aspect_ratio", "1:1") == "1:1"
             and not any(side.get("rotation") for side in video.get("side_data_list", [])), "video_profile")
    fps = Fraction(video["avg_frame_rate"])
    tick = Fraction(video["time_base"])
    _require(24 <= fps <= 60 and Fraction(video["r_frame_rate"]) == fps and tick > 0, "frame_rate")
    _require(3 <= Fraction(video["duration"]) <= 90, "video_duration")
    packets = sorted((p for p in info["packets"] if p["stream_index"] == video["index"]),
                     key=lambda p: int(p["pts"]))
    _require(len(info["packets"]) < 12000 and len(packets) == int(video["nb_frames"])
             and 3 <= len(packets) / fps <= 90, "packet_count")
    first = int(packets[0]["pts"])
    last_key = None
    for i, packet in enumerate(packets):
        # Presentation order accounts for B-frames. Allow one tick of rounding.
        _require(abs((int(packet["pts"]) - first) * tick - i / fps) <= min(tick, 1 / (2 * fps)),
                 "constant_frame_timing")
        if "K" in packet["flags"]:
            _require(_idr(stream, packet, int(video["nal_length_size"])), "idr_keyframe")
            _require(i == 0 if last_key is None else 2 <= (i - last_key) / fps <= 5, "gop_spacing")
            last_key = i
    _require(last_key is not None and (len(packets) - last_key) / fps <= 5, "final_gop_spacing")


def validate_reel_asset(asset, owner):
    if not owner or asset.owner_user_id != owner:
        raise HTTPException(404, "Media asset not found.")
    if (asset.media_type not in {"video", "reel"} or asset.mime_type != "video/mp4"
            or not 0 < asset.file_size <= MAX_REEL_BYTES
            or not re.fullmatch(r"[a-f0-9]{32}\.mp4", asset.storage_key)):
        raise HTTPException(422, "A registered Reel MP4 up to 300 MB is required.")
    try:
        with media_inspection_slot():
            snapshot = open_verified_video_snapshot(asset)
            try:
                validate_profile(_probe(snapshot.stream), snapshot.stream)
            finally:
                snapshot.close()
    except (FacebookVideoDeliveryConfigurationError, MediaExecutableUnavailable, VideoSnapshotCapacityError,
            MediaStorageConfigurationError, OSError, subprocess.TimeoutExpired):
        raise HTTPException(503, "Reel inspection is unavailable.") from None
    except (FacebookVideoDeliveryFileError, ValueError, KeyError, TypeError, IndexError,
            ArithmeticError, subprocess.CalledProcessError):
        raise HTTPException(422, "The registered MP4 does not meet Facebook Reel requirements.") from None
