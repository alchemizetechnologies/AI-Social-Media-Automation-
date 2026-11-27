import ipaddress
import os
import tempfile
import uuid
from pathlib import Path
from urllib.parse import urlsplit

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


def _media_type_from_signature(header: bytes) -> tuple[str, str, str]:
    for extension, (signature, mime_type) in IMAGE_SIGNATURES.items():
        if header.startswith(signature):
            return "image", extension, mime_type
    if len(header) >= 12 and header[4:8] == VIDEO_SIGNATURE:
        return "video", ".mp4", "video/mp4"
    raise MediaUploadError("Only JPEG, PNG, and MP4 media files are supported.")


def save_uploaded_media(
    uploaded_file: UploadFile,
    requested_media_type: str | None,
) -> dict[str, str | int]:
    base_url = _public_media_base_url()
    storage_dir = get_media_storage_dir()

    temporary_path: Path | None = None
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
            temporary_file.flush()

        filename = uuid.uuid4().hex + extension
        final_path = storage_dir / filename
        temporary_path.replace(final_path)
        media_type = (
            "reel"
            if requested_media_type == "reel" and detected_type == "video"
            else detected_type
        )
        return {
            "media_url": "{}/media/{}".format(base_url, filename),
            "filename": filename,
            "media_type": media_type,
            "size_bytes": size_bytes,
            "mime_type": mime_type,
        }
    except OSError:
        raise MediaUploadError("The media file could not be stored.") from None
    finally:
        if temporary_path is not None and temporary_path.exists():
            try:
                temporary_path.unlink()
            except OSError:
                raise MediaUploadError(
                    "The temporary media file could not be cleaned up."
                ) from None
