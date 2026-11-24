from sqlalchemy import Column, Integer, String, Text
from database import Base

class Post(Base):

    __tablename__ = "posts"

    id = Column(Integer, primary_key=True, index=True)
    caption = Column(Text)
    image_url = Column(String(500))
    platform = Column(String(50))
    status = Column(String(50))