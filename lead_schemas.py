from datetime import datetime
from pydantic import BaseModel, ConfigDict, Field, field_validator
import re
def _email(value):
    if value is not None and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", value): raise ValueError('Invalid email address.')
    return value
class LeadCreate(BaseModel):
    model_config=ConfigDict(extra="forbid")
    name:str=Field(min_length=1,max_length=255); email:str|None=Field(default=None,max_length=320); phone:str|None=Field(default=None,max_length=64); source:str|None=Field(default=None,max_length=64); platform:str|None=Field(default=None,max_length=32); campaign_id:str|None=None; requirements:str|None=None
    _valid_email=field_validator('email')(_email)
class LeadUpdate(BaseModel):
    model_config=ConfigDict(extra="forbid")
    name:str|None=Field(default=None,min_length=1,max_length=255); email:str|None=Field(default=None,max_length=320); phone:str|None=Field(default=None,max_length=64); source:str|None=Field(default=None,max_length=64); platform:str|None=Field(default=None,max_length=32); campaign_id:str|None=None; requirements:str|None=None; status:str|None=None
    _valid_email=field_validator('email')(_email)
class LeadNoteCreate(BaseModel):
    model_config=ConfigDict(extra="forbid")
    note:str=Field(min_length=1,max_length=10000)
