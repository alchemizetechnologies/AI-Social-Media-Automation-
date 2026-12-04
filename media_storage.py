import hashlib
import ipaddress
import os
import re
import tempfile
import uuid
from pathlib import Path
from urllib.parse import unquote, urlsplit

from fastapi import UploadFile


MAX_IMAGE_BYTES = 8_000_000
MAX_VIDEO_BYTES = 100_000_000
MAX_REEL_BYTES = 300_000_000
UPLOAD_CHUNK_BYTES = 1024 * 1024

IMAGE_SIGNATURES = {
    ".jpg": (b"\xff\xd8\xff", "image/jpeg"),
    ".png": (b"\x89PNG\r\n\x1a\n", "image/png"),
}
VIDEO_SIGNATURE = b"ftyp"
SUPPORTED_MP4_BRANDS = {
    b"isom",
    b"iso2",
    b"iso3",
    b"iso4",
    b"iso5",
    b"iso6",
    b"iso7",
    b"iso8",
    b"iso9",
    b"mp41",
    b"mp42",
    b"avc1",
    b"M4V ",
    b"M4VH",
    b"M4VP",
    b"MSNV",
}
UNSUPPORTED_IMAGE_BRANDS = {
    b"mif1",
    b"mif2",
    b"msf1",
    b"heif",
    b"heic",
    b"heix",
    b"hevc",
    b"hevx",
    b"heim",
    b"heis",
    b"hevm",
    b"hevs",
    b"avci",
    b"avcs",
    b"avif",
    b"avis",
}


class MediaStorageConfigurationError(Exception):
    pass


class MediaUploadError(Exception):
    pass


def get_media_storage_dir() -> Path:
    configured = os.getenv("MEDIA_STORAGE_DIR", "uploaded_media")
    path = Path(configured)
    if not path.is_absolute():
        path = Path(__file__).resolve().parent / path
    return path.resolve()


def _public_media_base_url() -> str:
    raw_url = os.getenv("PUBLIC_MEDIA_BASE_URL", "").strip()
    try:
        parsed = urlsplit(raw_url)
    except ValueError:
        parsed = None
    if (
        parsed is None
        or parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or parsed.hostname.casefold() in {"localhost"}
        or parsed.hostname.casefold().endswith(
            (".localhost", ".local", ".internal", ".test")
        )
    ):
        raise MediaStorageConfigurationError(
            "PUBLIC_MEDIA_BASE_URL must be a public HTTPS URL before media upload is enabled."
        )
    try:
        parsed.port
    except ValueError:
        raise MediaStorageConfigurationError(
            "PUBLIC_MEDIA_BASE_URL must be a valid public HTTPS URL."
        ) from None
    try:
        address = ipaddress.ip_address(parsed.hostname)
    except ValueError:
        address = None
    if address is not None and not address.is_global:
        raise MediaStorageConfigurationError(
            "PUBLIC_MEDIA_BASE_URL must be a public HTTPS URL before media upload is enabled."
        )
    return raw_url.rstrip("/")


def public_media_url(storage_key: str) -> str:
    if not re.fullmatch(r"[a-f0-9]{32}\.(?:jpg|png|mp4)", storage_key):
        raise MediaUploadError("The media storage key is invalid.")
    return "{}/media/{}".format(_public_media_base_url(), storage_key)


def is_managed_media_url(media_url: str) -> bool:
    try:
        parsed_url = urlsplit(media_url)
    except ValueError:
        return False

    def normalized_path_segments(path: str) -> list[str]:
        for _ in range(5):
            decoded_path = unquote(path)
            if decoded_path == path:
                break
            path = decoded_path
        segments = []
        for segment in path.replace("\\", "/").split("/"):
            if segment in ("", "."):
                continue
            if segment == "..":
                if segments:
                    segments.pop()
                continue
            segments.append(segment)
        return segments

    path_segments = normalized_path_segments(parsed_url.path)

    try:
        configured_url = urlsplit(os.getenv("PUBLIC_MEDIA_BASE_URL", "").strip())
        configured_host = configured_url.hostname
        request_host = parsed_url.hostname
        configured_port = configured_url.port or (
            443 if configured_url.scheme.casefold() == "https" else 80
        )
        request_port = parsed_url.port or (
            443 if parsed_url.scheme.casefold() == "https" else 80
        )
    except ValueError:
        configured_host = None
        request_host = None
        configured_port = None
        request_port = None

    if (
        configured_host
        and request_host
        and parsed_url.scheme.casefold() == configured_url.scheme.casefold()
        and request_host.rstrip(".").casefold()
        == configured_host.rstrip(".").casefold()
        and request_port == configured_port
    ):
        base_segments = normalized_path_segments(configured_url.path)
        if [part.casefold() for part in path_segments[: len(base_segments)]] == [
            part.casefold() for part in base_segments
        ]:
            path_segments = path_segments[len(base_segments) :]

    if not path_segments or path_segments[0].casefold() != "media":
        return False
    return True


def _media_type_from_signature(header: bytes) -> tuple[str, str, str]:
    for extension, (signature, mime_type) in IMAGE_SIGNATURES.items():
        if header.startswith(signature):
            return "image", extension, mime_type
    if header[4:8] == VIDEO_SIGNATURE and len(header) >= 12:
        major_brand = header[8:12]
        if major_brand in UNSUPPORTED_IMAGE_BRANDS:
            raise MediaUploadError(
                "Unsupported image format. Please upload a JPEG or PNG image."
            )
        if major_brand in SUPPORTED_MP4_BRANDS:
            return "video", ".mp4", "video/mp4"
    raise MediaUploadError("Only JPEG, PNG, and MP4 media files are supported.")


def save_uploaded_media(
    uploaded_file: UploadFile,
    requested_media_type: str | None,
) -> dict[str, str | int]:
    base_url = _public_media_base_url()
    storage_dir = get_media_storage_dir()

    temporary_path: Path | None = None
    final_path: Path | None = None
    final_created = False
    completed = False
    try:
        storage_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="wb",
            prefix=".upload-",
            suffix=".tmp",
            dir=storage_dir,
            delete=False,
        ) as temporary_file:
            temporary_path = Path(temporary_file.name)
            first_chunk = uploaded_file.file.read(UPLOAD_CHUNK_BYTES)
            detected_type, extension, mime_type = _media_type_from_signature(first_chunk)
            sha256 = hashlib.sha256()
            sha256.update(first_chunk)
            source_extension = Path(uploaded_file.filename or "").suffix.casefold()
            if detected_type == "video" and source_extension != ".mp4":
                raise MediaUploadError("MP4 uploads must use the .mp4 file extension.")
            if detected_type == "image" and source_extension:
                supported_extensions = (
                    {".jpg", ".jpeg"} if mime_type == "image/jpeg" else {".png"}
                )
                if source_extension not in supported_extensions:
                    raise MediaUploadError(
                        "The file extension does not match the detected image type."
                    )
            accepted_media_types = (
                None,
                detected_type,
                "reel" if detected_type == "video" else None,
            )
            if requested_media_type not in accepted_media_types:
                raise MediaUploadError(
                    "The declared media type does not match the uploaded file."
                )
            size_limit = MAX_IMAGE_BYTES
            if detected_type == "video":
                size_limit = (
                    MAX_REEL_BYTES
                    if requested_media_type == "reel"
                    else MAX_VIDEO_BYTES
                )
            size_bytes = len(first_chunk)
            if size_bytes > size_limit:
                    raise MediaUploadError(
                        "The uploaded media exceeds the supported size limit."
                    )
            if detected_type == "video":
                declared_mime_type = (uploaded_file.content_type or "").split(
                    ";", 1
                )[0].strip().casefold()
                if declared_mime_type != mime_type:
                    raise MediaUploadError(
                        "MP4 uploads must use the video/mp4 MIME type."
                    )
            elif uploaded_file.content_type not in (
                None,
                "",
                "application/octet-stream",
                mime_type,
            ):
                raise MediaUploadError(
                    "The uploaded Content-Type does not match the detected file type."
                )
            temporary_file.write(first_chunk)
            while True:
                chunk = uploaded_file.file.read(UPLOAD_CHUNK_BYTES)
                if not chunk:
                    break
                size_bytes += len(chunk)
                if size_bytes > size_limit:
                    raise MediaUploadError(
                        "The uploaded media exceeds the supported size limit."
                    )
                temporary_file.write(chunk)
                sha256.update(chunk)
            temporary_file.flush()

        filename = uuid.uuid4().hex + extension
        final_path = storage_dir / filename
        os.link(temporary_path, final_path)
        final_created = True
        temporary_path.unlink()
        temporary_path = None
        media_type = (
            "reel"
            if requested_media_type == "reel" and detected_type == "video"
            else detected_type
        )
        completed = True
        return {
            "media_url": "{}/media/{}".format(base_url, filename),
            "filename": filename,
            "media_type": media_type,
            "size_bytes": size_bytes,
            "mime_type": mime_type,
            "sha256_hex": sha256.hexdigest(),
        }
    except OSError:
        raise MediaUploadError("The media file could not be stored.") from None
    finally:
        cleanup_failed = False
        if temporary_path is not None and temporary_path.exists():
            try:
                temporary_path.unlink()
            except OSError:
                cleanup_failed = True
        if not completed and final_created and final_path is not None:
            try:
                final_path.unlink()
            except OSError:
                cleanup_failed = True
        if cleanup_failed:
            raise MediaUploadError("The media file could not be cleaned up.") from None


def delete_uploaded_media(storage_key: str) -> None:
    if not re.fullmatch(r"[a-f0-9]{32}\.(?:jpg|png|mp4)", storage_key):
        raise MediaUploadError("The media storage key is invalid.")
    final_path = get_media_storage_dir() / storage_key
    try:
        final_path.unlink(missing_ok=True)
    except OSError:
        raise MediaUploadError("The uploaded media file could not be removed.") from None
