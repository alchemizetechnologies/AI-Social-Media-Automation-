from pydantic import BaseModel

class PostCreate(BaseModel):
    caption: str
    image_url: str
    platform: str