"""Operator-only, read-only-first reconciliation for uncertain Facebook videos.

Run as a module: ``python -m scripts.reconcile_facebook_video``.
"""
import argparse
import json
import logging
import re
import sys
from datetime import datetime, timezone
from urllib.parse import quote, urlencode
from urllib.request import Request, build_opener, HTTPRedirectHandler

from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import sessionmaker

from database import SessionLocal
from facebook_credentials import get_facebook_page_access_token
from facebook_publishing import GRAPH_API_BASE_URL, get_facebook_graph_api_version
from models import FacebookVideoJob, Post, PublishingDestination, PublishingGroup

log = logging.getLogger("reconcile_facebook_video")
ID = re.compile(r"[A-Za-z0-9_-]{1,255}\Z", re.ASCII)


class Refuse(Exception):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None


def graph_read(token, version, path, fields):
    url = f"{GRAPH_API_BASE_URL}/{version}/{path}?{urlencode({'fields': fields})}"
    request = Request(url, headers={"Authorization": "Bearer " + token, "Accept": "application/json"})
    with build_opener(NoRedirect()).open(request, timeout=8) as response:
        payload = json.loads(response.read(1024 * 1024).decode("utf-8"))
    if not isinstance(payload, dict) or "error" in payload:
        raise Refuse("Meta returned no valid evidence.")
    return payload


def verify(db, owner, page_id, candidate_video_id, expected_caption):
    if not ID.fullmatch(page_id) or not ID.fullmatch(candidate_video_id):
        raise Refuse("Invalid Facebook ID.")
    token = get_facebook_page_access_token(db, owner, page_id)
    if not token:
        raise Refuse("No active owner-scoped Page credential.")
    version = get_facebook_graph_api_version()
    video = graph_read(token, version, quote(candidate_video_id, safe=""),
                       "id,from,created_time,description,permalink_url,status")
    if video.get("id") != candidate_video_id:
        raise Refuse("Video ID evidence mismatch.")
    source = video.get("from") or {}
    if source.get("id") != page_id:
        raise Refuse("Video is not owned by the target Page.")
    if video.get("description") != expected_caption:
        raise Refuse("Caption evidence mismatch.")
    status = video.get("status")
    if isinstance(status, dict):
        status = status.get("video_status") or status.get("status")
    if str(status).casefold() not in {"published", "ready"}:
        raise Refuse("Video is not published.")
    post = graph_read(token, version, quote(page_id, safe="") + "/feed",
                      "id,from,created_time,message,permalink_url,attachments")
    matches = []
    for item in post.get("data", []):
        attachments = json.dumps(item.get("attachments", {}), separators=(",", ":"))
        if candidate_video_id in attachments or item.get("message") == expected_caption:
            matches.append(item)
    if len(matches) != 1:
        raise Refuse("Page post evidence is missing or ambiguous.")
    item = matches[0]
    if (item.get("from") or {}).get("id") != page_id or not item.get("id") or not item.get("permalink_url"):
        raise Refuse("Page post ownership or permalink evidence is invalid.")
    return {"video_id": candidate_video_id, "post_id": item["id"],
            "permalink": item["permalink_url"], "created_time": video.get("created_time"),
            "caption": video.get("description"), "status": status}


def apply(db, owner, post_id, group_id, page_id, evidence, operator):
    if not operator.strip():
        raise Refuse("Operator identity is required.")
    post = db.scalar(select(Post).where(Post.id == post_id, Post.owner_user_id == owner).with_for_update())
    group = db.scalar(select(PublishingGroup).where(PublishingGroup.id == group_id, PublishingGroup.owner_user_id == owner).with_for_update())
    dest = db.scalar(select(PublishingDestination).where(PublishingDestination.post_id == post_id, PublishingDestination.group_id == group_id, PublishingDestination.owner_user_id == owner).with_for_update())
    job = db.scalar(select(FacebookVideoJob).where(FacebookVideoJob.post_id == post_id, FacebookVideoJob.owner_user_id == owner).with_for_update())
    if (not all((post, group, dest, job)) or post.facebook_page_id != page_id
            or dest.facebook_page_id != page_id or post.platform != "facebook"
            or post.media_type != "video" or job.media_asset_id != post.media_asset_id
            or dest.media_asset_id != post.media_asset_id):
        raise Refuse("Owner, Page, group or job binding mismatch.")
    if job.worker_lease_owner or job.worker_lease_expires_at or dest.lease_owner or dest.lease_expires_at:
        raise Refuse("Active lease prevents reconciliation.")
    if not job.external_request_started_at or dest.status not in {"reconciliation_required", "submitted"}:
        if (dest.status == "published" and job.state == "published"
                and post.facebook_video_id == evidence["video_id"]
                and post.facebook_post_id == evidence["post_id"]):
            return evidence
        raise Refuse("Job is not an uncertain submitted outcome.")
    if post.facebook_video_id and post.facebook_video_id != evidence["video_id"]:
        raise Refuse("Existing video ID conflicts with Meta evidence.")
    if post.facebook_post_id and post.facebook_post_id != evidence["post_id"]:
        raise Refuse("Existing post ID conflicts with Meta evidence.")
    now = datetime.now(timezone.utc)
    post.facebook_video_id = evidence["video_id"]
    post.facebook_post_id = evidence["post_id"]
    post.facebook_permalink = evidence["permalink"]
    post.status = post.facebook_status = "published"
    post.published_at = post.published_at or now
    job.state, job.phase = "published", "complete"
    job.completed_at = job.meta_publish_verified_at = now
    job.error_code = job.error_message = None
    job.next_poll_at = job.worker_lease_owner = job.worker_lease_expires_at = None
    dest.status, dest.error_code, dest.completed_at = "published", None, now
    remaining = db.scalar(select(PublishingDestination.id).where(
        PublishingDestination.group_id == group_id,
        PublishingDestination.id != dest.id,
        PublishingDestination.status.not_in(("published", "failed", "cancelled")),
    ).limit(1))
    if not remaining and not group.completed_at:
        group.completed_at = now
    return evidence


def main():
    p = argparse.ArgumentParser()
    mode = p.add_mutually_exclusive_group(required=True); mode.add_argument("--verify-only", action="store_true"); mode.add_argument("--apply", action="store_true")
    p.add_argument("--owner", required=True); p.add_argument("--post-id", type=int, required=True); p.add_argument("--group-id", required=True); p.add_argument("--page-id", required=True); p.add_argument("--video-id", required=True); p.add_argument("--caption", required=True); p.add_argument("--operator")
    p.add_argument("--operator-db-url", help="Dedicated reconciliation-role PostgreSQL URL; required with --apply")
    a = p.parse_args()
    if a.apply and not a.operator:
        p.error("--operator is required with --apply")
    # Credential lookup and Meta verification always use the application
    # runtime session. The restricted operator session is never used to read
    # credential tables or perform verification.
    with SessionLocal() as db:
        evidence = verify(db, a.owner, a.page_id, a.video_id, a.caption)
        db.rollback()
    if a.verify_only:
        print(json.dumps(evidence, sort_keys=True)); return 0
    if not a.operator_db_url:
        p.error("--operator-db-url is required with --apply")
    if input("Type RECONCILE to apply verified evidence: ") != "RECONCILE":
        raise Refuse("Operator confirmation was not provided.")
    operator_factory = sessionmaker(bind=create_engine(a.operator_db_url, pool_pre_ping=True))
    with operator_factory.begin() as db:
        result = db.execute(text("SELECT public.reconcile_facebook_video_publication(:post_id,:group_id,:video_id,:fb_post_id,:permalink,:operator,:evidence_hash)"), {
            "post_id": a.post_id, "group_id": a.group_id, "video_id": evidence["video_id"],
            "fb_post_id": evidence["post_id"], "permalink": evidence["permalink"],
            "operator": a.operator, "evidence_hash": __import__("hashlib").sha256(json.dumps(evidence, sort_keys=True).encode()).hexdigest(),
        }).scalar_one()
        if not result:
            raise Refuse("Database reconciliation did not confirm success.")
        print(json.dumps(evidence, sort_keys=True))
    return 0


if __name__ == "__main__":
    try: raise SystemExit(main())
    except Refuse as exc: print(f"reconciliation refused: {exc}", file=sys.stderr); raise SystemExit(2)
