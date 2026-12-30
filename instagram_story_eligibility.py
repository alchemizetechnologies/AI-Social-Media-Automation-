"""Operator-confirmed Instagram Story eligibility, fail-closed by default."""
import os
from datetime import datetime, timezone
from fastapi import HTTPException
from sqlalchemy import select
from models import InstagramAccountCredential, InstagramBusinessConnection

REQUIRED_SOURCE = "operator_instagram_settings"

def _authorized(operator_id: str) -> bool:
    allowed = {x.strip() for x in os.getenv("STORY_ELIGIBILITY_OPERATOR_IDS", "").split(",") if x.strip()}
    return bool(operator_id and operator_id in allowed)

def is_authorized_operator(operator_id: str) -> bool:
    return _authorized(operator_id)

def confirm_business_account(db, operator_id: str, owner: str, account_id: str, evidence: str):
    if not _authorized(operator_id):
        raise HTTPException(403, "An authorized Story eligibility operator is required.")
    if not evidence or len(evidence.strip()) < 10:
        raise HTTPException(422, "Operator evidence is required.")
    row = db.scalar(select(InstagramAccountCredential).where(
        InstagramAccountCredential.internal_user_id == owner,
        InstagramAccountCredential.instagram_user_id == account_id,
        InstagramAccountCredential.is_active.is_(True)))
    if row is None or row.business_connection_id is None:
        raise HTTPException(404, "Active Instagram account connection not found.")
    now = datetime.now(timezone.utc)
    row.operator_eligibility_status = "confirmed_business"
    row.operator_eligibility_source = REQUIRED_SOURCE
    row.operator_eligibility_verified_at = now
    row.operator_eligibility_operator = operator_id
    row.operator_eligibility_evidence = evidence.strip()[:2048]
    db.flush()
    return {"account_id": account_id, "status": row.operator_eligibility_status,
            "source": row.operator_eligibility_source, "verified_at": now}

def require_story_eligibility(account):
    if (getattr(account, "operator_eligibility_status", None) != "confirmed_business"
            or getattr(account, "operator_eligibility_source", None) != REQUIRED_SOURCE
            or getattr(account, "operator_eligibility_verified_at", None) is None):
        raise HTTPException(409, {"code": "instagram_account_ineligible", "message": "Instagram account eligibility is not verified."})

def invalidate_business_confirmation(account):
    account.operator_eligibility_status = None
    account.operator_eligibility_source = None
    account.operator_eligibility_verified_at = None
    account.operator_eligibility_operator = None
    account.operator_eligibility_evidence = None
