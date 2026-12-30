"""Optional PostgreSQL-backed AI worker; disabled unless AI_GENERATION_WORKER_ENABLED=1."""
import os, time, uuid
from pathlib import Path
from datetime import datetime, timedelta, timezone
from sqlalchemy import select
from database import SessionLocal
from models import AIGenerationJob, AIGenerationMedia, AIQuotaReservation
from fal_provider import FalProvider, FalProviderError, parse_image_results, parse_video_results
from ai_media import download_image, download_video, AIMediaError
from models import MediaAsset
from ai_generation import release_reservation, consume_reservation
from hashlib import sha256
from media_storage import get_media_storage_dir

def claim(db, worker_id):
    now=datetime.now(timezone.utc); job=db.scalar(select(AIGenerationJob).where(AIGenerationJob.status.in_(["queued","submitted","processing"]), (AIGenerationJob.lease_expires_at.is_(None)) | (AIGenerationJob.lease_expires_at < now)).order_by((AIGenerationJob.status == "queued"), AIGenerationJob.created_at).with_for_update(skip_locked=True))
    if not job:
        print(f"AI_CLAIM worker={worker_id} selected=none", flush=True); return None
    print(f"AI_CLAIM worker={worker_id} selected={job.id} status={job.status} lease={job.lease_owner}/{job.lease_expires_at}", flush=True)
    job.lease_owner=worker_id; job.lease_expires_at=now+timedelta(seconds=int(os.getenv("AI_GENERATION_LEASE_SECONDS","120"))); db.commit(); return job
def _fence(db, job, worker_id):
    now = datetime.now(timezone.utc)
    # Read only the lease columns from a separate SQL row.  Refreshing the ORM
    # entity here discards the uncommitted provider/status changes made during
    # this worker iteration.
    lease_owner, lease_expires_at = db.execute(select(AIGenerationJob.lease_owner, AIGenerationJob.lease_expires_at).where(AIGenerationJob.id == job.id)).one()
    if lease_owner != worker_id or (lease_expires_at and lease_expires_at <= now):
        raise RuntimeError("AI worker lease is no longer owned by this worker.")
def run_once():
    worker_id=f"ai-{uuid.uuid4()}"
    with SessionLocal() as db:
        job=claim(db,worker_id)
        if not job:return False
        try:
            provider=FalProvider()
            if job.status=="queued":
                arguments={"prompt":job.prompt,**(job.parameters or {})}
                source_id=(job.parameters or {}).get("source_media_asset_id")
                if source_id:
                    source=db.scalar(select(MediaAsset).where(MediaAsset.id==source_id,MediaAsset.owner_user_id==job.owner_user_id))
                    if source is None or source.media_type != "image": raise FalProviderError("Source image is unavailable.")
                    root=get_media_storage_dir(); path=(root/source.storage_key).resolve()
                    if root not in path.parents or not path.is_file(): raise FalProviderError("Source image file is unavailable.")
                    arguments["image_url"]=provider.upload_image(path.read_bytes(),source.mime_type)
                    arguments.pop("source_media_asset_id",None)
                result=provider.submit(job.model,arguments); print(f"AI_SUBMIT job={job.id} result_id={bool(result.get('request_id') or result.get('requestId'))}", flush=True); job.provider_request_id=result.get("request_id") or result.get("requestId"); job.status="submitted"; job.attempt_count+=1
            elif job.provider_request_id:
                state=provider.status(job.model,job.provider_request_id).get("status")
                if state in {"COMPLETED","completed"}:
                    if job.content_type == "text":
                        payload = provider.result(job.model,job.provider_request_id)
                        if not isinstance(payload, dict): raise FalProviderError("Text provider returned an invalid response.")
                        result = {"caption": payload.get("caption"), "hashtags": payload.get("hashtags", []), "call_to_action": payload.get("call_to_action")}
                        if job.parameters.get("text_kind") == "hashtags": result["caption"] = None
                        if not isinstance(result["hashtags"], list): raise FalProviderError("Text provider returned invalid hashtags.")
                        job.parameters = {**(job.parameters or {}), "result": result}; job.status="completed"; job.completed_at=datetime.now(timezone.utc)
                        reservation=db.scalar(select(AIQuotaReservation).where(AIQuotaReservation.job_id==job.id,AIQuotaReservation.owner_user_id==job.owner_user_id))
                        if reservation and reservation.state=="reserved": reservation.state="consumed"; reservation.consumed_at=job.completed_at; reservation.provider_cost=None
                        # The shared finalization block below is media-specific.
                        # Keep it harmless for text jobs while retaining the same
                        # lease fencing and commit path.
                        output=[]; is_video=False; job.parameters={**(job.parameters or {}), "num_images": 0}
                    else:
                        is_video = job.content_type in {"video", "reel"} or (job.content_type == "story" and (job.parameters or {}).get("media_kind") == "video")
                        output=parse_video_results(provider.result(job.model,job.provider_request_id)) if is_video else parse_image_results(provider.result(job.model,job.provider_request_id))
                    expected=int((job.parameters or {}).get("num_images",1))
                    if len(output)!=expected: raise FalProviderError("Provider returned an unexpected image count.")
                    for index,item in enumerate(output):
                        if db.scalar(select(AIGenerationMedia).where(AIGenerationMedia.job_id==job.id,AIGenerationMedia.output_index==index)): continue
                        downloader=download_video if is_video else download_image
                        key,size,mime,data=downloader(item["url"],sha256(f"{job.id}:{index}".encode()).hexdigest()[:32])
                        asset=db.scalar(select(MediaAsset).where(MediaAsset.storage_key==key,MediaAsset.owner_user_id==job.owner_user_id))
                        if asset is None:
                            asset_type = "video" if is_video else "image"
                            asset=MediaAsset(owner_user_id=job.owner_user_id,storage_key=key,media_type=asset_type,mime_type=mime,file_size=size,sha256_hex=sha256(data).hexdigest()); db.add(asset); db.flush()
                        db.add(AIGenerationMedia(job_id=job.id,owner_user_id=job.owner_user_id,media_asset_id=asset.id,output_index=index))
                    job.media_asset_id=db.scalar(select(AIGenerationMedia.media_asset_id).where(AIGenerationMedia.job_id==job.id,AIGenerationMedia.output_index==0)); job.status="completed"; job.completed_at=datetime.now(timezone.utc)
                    reservation=db.scalar(select(AIQuotaReservation).where(AIQuotaReservation.job_id==job.id,AIQuotaReservation.owner_user_id==job.owner_user_id))
                    if reservation and reservation.state=="reserved": reservation.state="consumed"; reservation.consumed_at=job.completed_at; reservation.provider_cost=None
                elif state in {"FAILED","failed"}: job.status="failed"; job.error_code="provider_failed"; release_reservation(db,job.owner_user_id,job.id,True)
                else: job.status="processing"
            _fence(db, job, worker_id)
            job.lease_owner=None; job.lease_expires_at=None; db.commit(); return True
        except AIMediaError as exc:
            # The provider request already exists; retain the job for polling/finalization
            # recovery and never submit a second billable request.
            job.status="processing"; job.error_code="media_finalization_error"; job.error_detail=str(exc)
            job.lease_owner=None; job.lease_expires_at=None; db.commit(); return True
        except FalProviderError as exc:
            uncertain = bool(getattr(exc, "uncertain", False))
            job.status="reconciliation_required" if job.provider_request_id or uncertain else "failed"; job.error_code="provider_error"; job.error_detail=str(exc); job.lease_owner=None; job.lease_expires_at=None
            if not job.provider_request_id and not uncertain: release_reservation(db,job.owner_user_id,job.id,True)
            else: db.commit()
            return True
def main():
    while os.getenv("AI_GENERATION_WORKER_ENABLED","0").lower() in {"1","true","yes"}: run_once(); time.sleep(float(os.getenv("AI_GENERATION_POLL_SECONDS","5")))
if __name__=="__main__": main()
