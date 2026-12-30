"""Fail-closed validation shared by Story publishing entry points."""
import hashlib, json, os, subprocess
from pathlib import Path
from typing import Any

from fastapi import HTTPException
try:
    from PIL import Image
except ImportError:  # pragma: no cover - deployment dependency check
    Image = None
from sqlalchemy import select

from media_storage import MAX_IMAGE_BYTES, MAX_VIDEO_BYTES, get_media_storage_dir
from models import (FacebookPageCredential, InstagramAccountCredential,
                    InstagramBusinessConnection, InstagramBusinessConnectionPermission,
                    MediaAsset)
from instagram_oauth import INSTAGRAM_REQUIRED_PERMISSIONS
from instagram_story_eligibility import require_story_eligibility

def _invalid(code: str, message: str, **extra: Any) -> None:
    detail = {"code": code, "message": message, **extra}
    raise HTTPException(status_code=422, detail=detail)

def validate_story_asset(db, owner: str, asset_id: str, declared_type: str) -> MediaAsset:
    asset = db.scalar(select(MediaAsset).where(MediaAsset.id == str(asset_id), MediaAsset.owner_user_id == owner))
    if asset is None:
        raise HTTPException(status_code=404, detail={"code": "media_not_found", "message": "Media asset not found."})
    if declared_type not in {"image", "video"} or asset.media_type != declared_type:
        _invalid("unsupported_story_media", "Stories support only an asset whose physical type is image or video.")
    if asset.mime_type not in ({"image/jpeg", "image/png"} if declared_type == "image" else {"video/mp4"}):
        _invalid("invalid_story_mime", "The Story asset MIME type is not supported.")
    limit = MAX_IMAGE_BYTES if declared_type == "image" else MAX_VIDEO_BYTES
    if not asset.file_size or asset.file_size <= 0 or asset.file_size > limit:
        _invalid("invalid_story_size", "The Story asset exceeds the supported size limit.", max_bytes=limit)
    path = get_media_storage_dir() / Path(asset.storage_key).name
    try:
        data = path.read_bytes()
    except OSError:
        _invalid("media_unavailable", "The Story asset is not available in managed storage.")
    if len(data) != asset.file_size or hashlib.sha256(data).hexdigest() != asset.sha256_hex:
        _invalid("media_integrity_failed", "The Story asset failed integrity validation.")
    if declared_type == "image":
        if Image is None:
            _invalid("media_inspection_unavailable", "Image inspection is unavailable on this server.")
        try:
            with Image.open(path) as image:
                image.verify()
            with Image.open(path) as image:
                width, height = image.size
        except Exception:
            _invalid("invalid_story_image", "The Story image is not decodable.")
        if width < 1 or height < 1:
            _invalid("invalid_story_dimensions", "The Story image dimensions are invalid.")
    else:
        probe = subprocess.run([os.getenv("INSTAGRAM_AUTO_SYNC_FFPROBE_PATH", "ffprobe"), "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=codec_type,width,height,duration", "-of", "json", str(path)], capture_output=True, text=True, timeout=15)
        try:
            stream = json.loads(probe.stdout)["streams"][0]
            if probe.returncode or stream.get("codec_type") != "video" or float(stream.get("duration", 0) or 0) <= 0:
                raise ValueError
        except Exception:
            _invalid("invalid_story_video", "The Story video failed FFprobe validation.")
    return asset

def validate_story_facebook_target(credential: FacebookPageCredential) -> None:
    if not credential.is_active or not credential.encrypted_access_token:
        raise HTTPException(status_code=409, detail={"code": "facebook_page_unavailable", "message": "Facebook Page connection is inactive or unavailable."})

def validate_story_instagram_target(db, owner: str, account_id: str) -> None:
    row = db.execute(select(InstagramAccountCredential, InstagramBusinessConnection).join(InstagramBusinessConnection, (InstagramBusinessConnection.id == InstagramAccountCredential.business_connection_id) & (InstagramBusinessConnection.internal_user_id == InstagramAccountCredential.internal_user_id)).where(InstagramAccountCredential.internal_user_id == owner, InstagramAccountCredential.instagram_user_id == account_id)).one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail={"code": "instagram_account_not_found", "message": "Instagram connection not found."})
    account, connection = row
    if not account.is_active or connection.connection_status != "active" or not account.encrypted_access_token and not connection.encrypted_system_user_token:
        raise HTTPException(status_code=409, detail={"code": "instagram_account_unavailable", "message": "Instagram connection is inactive or unavailable."})
    # The configured Facebook Login product uses the Instagram Business
    # publishing permissions. Do not treat Creator/null metadata as eligible
    # without a separately verified authentication product.
    require_story_eligibility(account)
    permissions = set(db.scalars(select(InstagramBusinessConnectionPermission.permission).where(InstagramBusinessConnectionPermission.business_connection_id == connection.id, InstagramBusinessConnectionPermission.internal_user_id == owner, InstagramBusinessConnectionPermission.verified_granted_at.is_not(None))).all())
    if not set(INSTAGRAM_REQUIRED_PERMISSIONS).issubset(permissions):
        raise HTTPException(status_code=403, detail={"code": "instagram_story_permission_missing", "message": "Instagram Story publishing permissions are not verified."})
