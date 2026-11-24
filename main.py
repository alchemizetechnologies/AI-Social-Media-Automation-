
from fastapi import FastAPI, Depends
from sqlalchemy.orm import Session

from database import engine, Base, SessionLocal
from models import Post
from schma import PostCreate

app = FastAPI()

Base.metadata.create_all(bind=engine)

def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

@app.get("/")
def home():
    return {"message": "Social Media Backend Running"}

@app.post("/posts/create")
def create_post(post: PostCreate, db: Session = Depends(get_db)):

    new_post = Post(
        caption=post.caption,
        image_url=post.image_url,
        platform=post.platform,
        status="pending"
    )

    db.add(new_post)
    db.commit()
    db.refresh(new_post)

    return {
        "message": "Post Created Successfully",
        "post_id": new_post.id
    }
