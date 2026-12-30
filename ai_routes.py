from uuid import UUID
from fastapi import APIRouter, Depends, Header, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session
from authentication import AuthenticatedUser, get_current_user
from database import SessionLocal
import ai_generation
router=APIRouter(prefix="/ai",tags=["ai-generation"])
class ImageRequest(BaseModel):
    model_config=ConfigDict(extra="forbid")
    prompt:str=Field(min_length=1,max_length=4000)
    negative_prompt:str|None=Field(default=None,max_length=2000)
    aspect_ratio:str="square"
    num_images:int=Field(default=1,ge=1,le=4)
    model:str|None=None
    @classmethod
    def __get_pydantic_json_schema__(cls,core_schema,handler): return handler(core_schema)
class VideoRequest(BaseModel):
    model_config=ConfigDict(extra="forbid")
    prompt:str=Field(min_length=1,max_length=4000)
    duration:int=Field(default=5,ge=1,le=30)
    aspect_ratio:str="landscape"
    model:str|None=None
    source_media_asset_id:str|None=None
class StoryRequest(VideoRequest):
    media_kind: str = "image"
class TextRequest(BaseModel):
    model_config=ConfigDict(extra="forbid")
    prompt: str = Field(min_length=1,max_length=4000)
    content_description: str|None = Field(default=None,max_length=4000)
    media_asset_id: str|None = None
    platform: str = "instagram"
    language: str = Field(default="en",min_length=2,max_length=16)
    tone: str = Field(default="friendly",min_length=2,max_length=32)
    caption_length: str = "medium"
    hashtag_count: int = Field(default=5,ge=0,le=30)
    call_to_action: bool = True
    text_kind: str = "caption"
    model: str|None = None
def get_db():
    db=SessionLocal()
    try: yield db
    finally: db.close()
def owner(user):
    from fastapi import HTTPException
    if not user.internal_user_id: raise HTTPException(401,"Authenticated internal user is required.")
    return user.internal_user_id
@router.post("/generate/image")
def generate_image(request:ImageRequest,idempotency_key:str=Header(...,alias="Idempotency-Key",min_length=1,max_length=128),db:Session=Depends(get_db),user:AuthenticatedUser=Depends(get_current_user)):
    if request.aspect_ratio not in ai_generation.ASPECT_RATIOS: from fastapi import HTTPException; raise HTTPException(422,"Unsupported aspect ratio.")
    return ai_generation.create(db,owner(user),request,idempotency_key)
@router.post("/generate/video")
def generate_video(request:VideoRequest,idempotency_key:str=Header(...,alias="Idempotency-Key",min_length=1,max_length=128),db:Session=Depends(get_db),user:AuthenticatedUser=Depends(get_current_user)):
    from fastapi import HTTPException
    if request.aspect_ratio not in ai_generation.ASPECT_RATIOS: raise HTTPException(422,"Unsupported aspect ratio.")
    if request.source_media_asset_id:
        from models import MediaAsset
        if not db.scalar(__import__('sqlalchemy').select(MediaAsset).where(MediaAsset.id==request.source_media_asset_id,MediaAsset.owner_user_id==owner(user))): raise HTTPException(404,"Source media asset not found.")
    return ai_generation.create(db,owner(user),request,idempotency_key,"video")
@router.post("/generate/reel")
def generate_reel(request:VideoRequest,idempotency_key:str=Header(...,alias="Idempotency-Key",min_length=1,max_length=128),db:Session=Depends(get_db),user:AuthenticatedUser=Depends(get_current_user)):
    from fastapi import HTTPException
    if request.aspect_ratio != "vertical": raise HTTPException(422,"Reels require the vertical 9:16 aspect ratio.")
    if request.source_media_asset_id:
        from models import MediaAsset
        if not db.scalar(__import__('sqlalchemy').select(MediaAsset).where(MediaAsset.id==request.source_media_asset_id,MediaAsset.owner_user_id==owner(user),MediaAsset.media_type=="image")): raise HTTPException(404,"Source image asset not found.")
    return ai_generation.create(db,owner(user),request,idempotency_key,"reel")
@router.post("/generate/story")
def generate_story(request:StoryRequest,idempotency_key:str=Header(...,alias="Idempotency-Key",min_length=1,max_length=128),db:Session=Depends(get_db),user:AuthenticatedUser=Depends(get_current_user)):
    from fastapi import HTTPException
    if request.aspect_ratio != "vertical": raise HTTPException(422,"Stories require the vertical 9:16 aspect ratio.")
    if request.media_kind not in {"image", "video"}: raise HTTPException(422,"Story media_kind must be image or video.")
    if request.media_kind == "image" and request.duration != 5: raise HTTPException(422,"Image Stories do not accept a video duration.")
    if request.source_media_asset_id:
        from models import MediaAsset
        expected = "image" if request.media_kind == "video" else request.media_kind
        if not db.scalar(__import__('sqlalchemy').select(MediaAsset).where(MediaAsset.id==request.source_media_asset_id,MediaAsset.owner_user_id==owner(user),MediaAsset.media_type==expected)): raise HTTPException(404,"Source media asset not found.")
    return ai_generation.create(db,owner(user),request,idempotency_key,"story")
def _generate_text(kind,request:TextRequest,idempotency_key,db,user):
    from fastapi import HTTPException
    if request.platform not in {"facebook","instagram"}: raise HTTPException(422,"Unsupported platform.")
    if request.caption_length not in {"short","medium","long"}: raise HTTPException(422,"Unsupported caption length.")
    request.text_kind = kind
    if request.platform == "instagram" and request.hashtag_count > 30: raise HTTPException(422,"Instagram supports at most 30 hashtags.")
    if request.media_asset_id:
        from models import MediaAsset
        if not db.scalar(__import__('sqlalchemy').select(MediaAsset).where(MediaAsset.id==request.media_asset_id,MediaAsset.owner_user_id==owner(user))): raise HTTPException(404,"Media asset not found.")
    return ai_generation.create(db,owner(user),request,idempotency_key,"text")
@router.post("/generate/caption")
def generate_caption(request:TextRequest,idempotency_key:str=Header(...,alias="Idempotency-Key",min_length=1,max_length=128),db:Session=Depends(get_db),user:AuthenticatedUser=Depends(get_current_user)): return _generate_text("caption",request,idempotency_key,db,user)
@router.post("/generate/hashtags")
def generate_hashtags(request:TextRequest,idempotency_key:str=Header(...,alias="Idempotency-Key",min_length=1,max_length=128),db:Session=Depends(get_db),user:AuthenticatedUser=Depends(get_current_user)): return _generate_text("hashtags",request,idempotency_key,db,user)
@router.get("/jobs/{job_id}")
def job(job_id:UUID,db:Session=Depends(get_db),user:AuthenticatedUser=Depends(get_current_user)): return ai_generation.get(db,owner(user),job_id)
@router.get("/history")
def jobs(page:int=Query(1,ge=1),page_size:int=Query(20,ge=1,le=100),db:Session=Depends(get_db),user:AuthenticatedUser=Depends(get_current_user)): return ai_generation.history(db,owner(user),page,page_size)
@router.get("/usage")
def usage(db:Session=Depends(get_db),user:AuthenticatedUser=Depends(get_current_user)): return ai_generation.usage(db,owner(user))
