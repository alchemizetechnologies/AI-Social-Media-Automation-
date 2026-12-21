"""Verify and optionally reconcile one Facebook image publication.

Default mode is verify-only. Applying requires --apply and --confirm, an
operator database URL, and the dedicated facebook_image_reconciler role.
"""
import argparse, json, sys
from datetime import datetime, timezone
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError

from sqlalchemy import create_engine, text
from database import SessionLocal
from facebook_credentials import get_facebook_page_access_token
from facebook_publishing import get_facebook_graph_api_version

def graph_get(path, token, params):
    url = f"https://graph.facebook.com/{get_facebook_graph_api_version()}/{path}?" + urlencode(params)
    req = Request(url, headers={"Authorization": f"Bearer {token}", "Accept": "application/json"})
    try:
        with urlopen(req, timeout=20) as response:
            body = json.loads(response.read().decode())
    except HTTPError as exc:
        raise RuntimeError(f"Meta Graph verification failed: HTTP {exc.code}.") from None
    except (URLError, TimeoutError, OSError):
        raise RuntimeError("Meta Graph verification failed: transport error.") from None
    if not isinstance(body, dict) or body.get("error"):
        raise RuntimeError("Meta Graph verification failed.")
    return body

def verify(owner, page, caption, post_id, photo_id, published_at, permalink):
    db = SessionLocal()
    try:
        token = get_facebook_page_access_token(db, owner, page)
        if not token: raise RuntimeError("Owner-scoped Page credential unavailable.")
        edge_fields = {
            # These are the fields supported by the previously verified Page
            # published_posts retrieval. Keep each edge's field set narrow.
            "published_posts": "id,from,is_published,permalink_url,created_time,message,attachments{media_type,target}",
            "feed": "id,from,is_published,permalink_url,created_time,message,attachments{media_type,target}",
        }
        rows = []
        for edge in ("published_posts", "feed"):
            page_data = graph_get(page + "/" + edge, token, {"fields": edge_fields[edge], "limit": "100"})
            rows.extend(page_data.get("data", []))
        matches = [r for r in rows if r.get("id") == post_id or r.get("id") == photo_id or caption == (r.get("message") or r.get("name"))]
        if len({r.get("id") for r in matches}) != 1: raise RuntimeError("Meta evidence is not exactly one matching publication.")
        row = matches[0]
        if row.get("from", {}).get("id") != page or row.get("permalink_url") != permalink: raise RuntimeError("Meta ownership or permalink evidence mismatch.")
        if row.get("is_published") is False: raise RuntimeError("Meta publication is not marked published.")
        attachments = row.get("attachments", {}).get("data", [])
        if not any(str(item.get("target", {}).get("id")) == photo_id for item in attachments if isinstance(item, dict)):
            raise RuntimeError("Meta photo attachment evidence mismatch.")
        if row.get("created_time") and abs((datetime.fromisoformat(row["created_time"].replace("Z", "+00:00")) - datetime.fromisoformat(published_at.replace("Z", "+00:00"))).total_seconds()) > 300: raise RuntimeError("Meta timestamp evidence mismatch.")
        return row
    finally: db.close()

def main():
    p = argparse.ArgumentParser()
    p.add_argument("--owner", required=True); p.add_argument("--page", required=True); p.add_argument("--local-post-id", required=True, type=int); p.add_argument("--post-id", required=True); p.add_argument("--photo-id", required=True); p.add_argument("--group-id", required=True); p.add_argument("--destination-id", required=True); p.add_argument("--caption", required=True); p.add_argument("--published-at", required=True); p.add_argument("--permalink", required=True); p.add_argument("--operator", required=True); p.add_argument("--operator-db-url"); p.add_argument("--apply", action="store_true"); p.add_argument("--confirm", action="store_true")
    a = p.parse_args()
    evidence = {"post_id": a.post_id, "photo_id": a.photo_id, "facebook_post_id": a.post_id, "page_id": a.page, "caption": a.caption, "published_at": a.published_at, "permalink": a.permalink, "is_published": True}
    row = verify(a.owner, a.page, a.caption, a.post_id, a.photo_id, a.published_at, a.permalink)
    print(json.dumps({"verified": True, "remote_id": row.get("id"), "permalink": row.get("permalink_url")}, ensure_ascii=False))
    if not a.apply: return 0
    if not a.confirm or not a.operator_db_url: raise SystemExit("--apply requires --confirm and --operator-db-url")
    digest = __import__("hashlib").sha256("\x1f".join(str(evidence[k]) for k in ("post_id","photo_id","facebook_post_id","page_id","caption","published_at","permalink")).encode()).hexdigest()
    with create_engine(a.operator_db_url).begin() as db:
        db.execute(text("SELECT public.reconcile_facebook_image_publication(:p,:g,:d,:fp,:photo,:page,:caption,:published,:url,:operator,:hash)"), {"p": a.local_post_id, "g": a.group_id, "d": a.destination_id, "fp": a.post_id, "photo": a.photo_id, "page": a.page, "caption": a.caption, "published": a.published_at, "url": a.permalink, "operator": a.operator, "hash": digest})
    return 0

if __name__ == "__main__": sys.exit(main())
