import os
from fastapi import APIRouter, Header, HTTPException, Request
from fastapi.responses import Response
from database import SessionLocal
from meta_lead_capture import verify_signature, accept_payload

router = APIRouter(prefix="/integrations/meta/leads", tags=["meta-lead-capture"])

@router.get("/webhook")
async def verify_webhook(request: Request):
    q = request.query_params
    if q.get("hub.mode") != "subscribe" or not hmac_compare(q.get("hub.verify_token", ""), os.getenv("META_LEAD_WEBHOOK_VERIFY_TOKEN", "")):
        raise HTTPException(403, "Webhook verification failed.")
    return Response(q.get("hub.challenge", ""), media_type="text/plain")

def hmac_compare(a: str, b: str) -> bool:
    import hmac
    return bool(a and b and hmac.compare_digest(a, b))

@router.post("/webhook", status_code=200)
async def receive_webhook(request: Request, x_hub_signature_256: str | None = Header(default=None)):
    raw = await request.body()
    if not verify_signature(raw, x_hub_signature_256):
        raise HTTPException(403, "Invalid webhook signature.")
    try: payload = await request.json()
    except Exception: raise HTTPException(400, "Invalid webhook payload.") from None
    db = SessionLocal()
    try:
        accepted = accept_payload(db, payload)
        return {"accepted": accepted}
    finally: db.close()
