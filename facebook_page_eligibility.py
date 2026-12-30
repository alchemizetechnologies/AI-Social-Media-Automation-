"""Strict, non-interactive Facebook Page eligibility refresh for workers."""
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from facebook_credentials import get_facebook_page_access_token, decrypt_facebook_user_token
from facebook_publishing import _graph_request, get_facebook_graph_api_version
from facebook_publishing import FacebookGraphAPIError, FacebookTransportError
from models import FacebookPageCredential, FacebookStoryEligibilityEvidence, FacebookUserCredential

REQUIRED_PERMISSIONS = {"pages_show_list", "pages_read_engagement", "pages_manage_posts", "pages_read_user_content"}
REQUIRED_TASKS = {"CREATE_CONTENT", "MANAGE"}
EVIDENCE_TTL = timedelta(minutes=30)


class FacebookEligibilityError(Exception):
    pass

def _provider_state(error):
    if isinstance(error, FacebookTransportError): return None
    if not isinstance(error, FacebookGraphAPIError): return None
    if error.error_code == 190 and error.error_subcode in {463, 467}:
        return "expired"
    if error.error_code == 190 and error.error_subcode in {458, 459, 460}:
        return "revoked"
    if error.error_code in {10, 200}:
        return "reconnect_required"
    return None


def ensure_facebook_page_eligibility(db, owner_id, page_id, request=_graph_request, force_refresh=False):
    credential = db.scalar(select(FacebookPageCredential).where(
        FacebookPageCredential.internal_user_id == owner_id,
        FacebookPageCredential.page_id == page_id,
        FacebookPageCredential.is_active.is_(True),
    ).with_for_update())
    if credential is None:
        raise FacebookEligibilityError("Facebook Page connection requires reconnection.")
    now = datetime.now(timezone.utc)
    evidence = db.scalar(select(FacebookStoryEligibilityEvidence).where(
        FacebookStoryEligibilityEvidence.internal_user_id == owner_id,
        FacebookStoryEligibilityEvidence.page_id == page_id,
        FacebookStoryEligibilityEvidence.page_credential_id == credential.id,
    ).with_for_update())
    expires_at = evidence.expires_at.replace(tzinfo=timezone.utc) if evidence is not None and evidence.expires_at.tzinfo is None else (evidence.expires_at if evidence is not None else None)
    if (not force_refresh and evidence is not None and evidence.credential_key_version == credential.encryption_key_version
            and expires_at > now and evidence.pages_manage_posts == "granted"
            and REQUIRED_TASKS.intersection(set((evidence.verified_tasks or "").split(",")))):
        return evidence
    user_credential = db.scalar(select(FacebookUserCredential).where(FacebookUserCredential.internal_user_id == owner_id, FacebookUserCredential.status == "active").with_for_update())
    if user_credential is None or (user_credential.token_expires_at and user_credential.token_expires_at <= now):
        raise FacebookEligibilityError("Facebook Page connection requires reconnection.")
    try:
        token = decrypt_facebook_user_token(user_credential.encrypted_access_token, owner_id, user_credential.provider_user_id, user_credential.encryption_key_version)
    except Exception as exc:
        raise FacebookEligibilityError("Facebook Page connection requires reconnection.") from exc
    try:
        permissions = request("GET", "me/permissions", token, get_facebook_graph_api_version())
        pages = request("GET", "me/accounts", token, get_facebook_graph_api_version(),
                        params={"fields": "id,name,tasks"})
    except Exception as exc:
        state = _provider_state(exc)
        if state:
            user_credential.status = state
            if state in {"revoked", "reconnect_required"}:
                user_credential.revoked_at = now
            db.flush()
            raise FacebookEligibilityError("Facebook authorization requires reconnection.") from exc
        raise FacebookEligibilityError("Facebook Page eligibility could not be refreshed.") from exc
    permission_map = {}
    for item in permissions.get("data", []) if isinstance(permissions, dict) else []:
        if isinstance(item, dict) and isinstance(item.get("permission"), str):
            permission_map[item["permission"]] = item.get("status")
    page = next((item for item in pages.get("data", []) if isinstance(item, dict) and item.get("id") == page_id), None) if isinstance(pages, dict) else None
    tasks = page.get("tasks") if isinstance(page, dict) else None
    if page is None or not isinstance(tasks, list):
        raise FacebookEligibilityError("Facebook Page identity or tasks could not be verified.")
    task_set = {str(task).upper() for task in tasks}
    if REQUIRED_TASKS.isdisjoint(task_set) or any(permission_map.get(p) != "granted" for p in REQUIRED_PERMISSIONS):
        raise FacebookEligibilityError("Facebook Page lacks required publishing permissions or tasks.")
    values = dict(internal_user_id=owner_id, page_credential_id=credential.id, page_id=page_id,
                  credential_key_version=credential.encryption_key_version,
                  pages_show_list=permission_map["pages_show_list"],
                  pages_read_engagement=permission_map["pages_read_engagement"],
                  pages_manage_posts=permission_map["pages_manage_posts"],
                  pages_read_user_content=permission_map["pages_read_user_content"],
                  verified_tasks=",".join(sorted(task_set)), verified_at=now,
                  expires_at=now + EVIDENCE_TTL, provenance="facebook_worker_refresh")
    if evidence is None:
        evidence = FacebookStoryEligibilityEvidence(**values); db.add(evidence)
    else:
        for key, value in values.items(): setattr(evidence, key, value)
    db.flush()
    return evidence
