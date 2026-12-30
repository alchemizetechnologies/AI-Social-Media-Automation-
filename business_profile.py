from datetime import datetime, timezone
from urllib.parse import urljoin, urlsplit
import ipaddress, socket
import http.client, ssl
from html.parser import HTMLParser
from urllib.request import Request, urlopen
from fastapi import HTTPException
from sqlalchemy import select
from models import BusinessProfile

FIELDS = ("company_name","industry","description","products_services","website_url","location","contact_details","logo","brand_colors","target_audience","brand_tone","preferred_language","social_media_goals")

def _valid_url(value):
    p=urlsplit(value)
    if p.scheme != "https" or not p.hostname or p.username or p.password or p.fragment: raise HTTPException(422,"Use a public HTTPS website URL.")
    try: addrs=socket.getaddrinfo(p.hostname,443,type=socket.SOCK_STREAM)
    except OSError: raise HTTPException(422,"Website host could not be resolved.") from None
    public_ip = None
    for item in addrs:
        ip=ipaddress.ip_address(item[4][0])
        if not ip.is_global: raise HTTPException(422,"Private or non-public website addresses are not allowed.")
        public_ip = public_ip or str(ip)
    return value, public_ip

class _Text(HTMLParser):
    def __init__(self): super().__init__(); self.parts=[]
    def handle_data(self,data):
        if data.strip(): self.parts.append(data.strip())

def preview(url):
    current, public_ip=_valid_url(url); chunks=[]
    for _ in range(4):
        # Re-resolve immediately before each request and after every redirect;
        # the URL is never trusted merely because its first DNS answer was public.
        current, public_ip=_valid_url(current)
        parsed=urlsplit(current); context=ssl.create_default_context()
        try:
            connection=http.client.HTTPSConnection(public_ip,443,timeout=8,context=context)
            path=parsed.path or "/"; path += ("?"+parsed.query) if parsed.query else ""
            connection.request("GET",path,headers={"Host":parsed.hostname,"User-Agent":"BusinessProfilePreview/1.0"})
            response=connection.getresponse()
            if response.status >= 400: break
            if response.headers.get_content_type() not in {"text/html","application/xhtml+xml"}: break
            length=response.headers.get("Content-Length")
            if length and int(length)>512*1024: raise HTTPException(422,"Website response is too large.")
            data=response.read(512*1024+1)
            if len(data)>512*1024: raise HTTPException(422,"Website response is too large.")
            parser=_Text(); parser.feed(data.decode("utf-8","replace")); chunks.extend(parser.parts)
            location=response.getheader("Location") or current
        except Exception: break
        if location == current: break
        current=_valid_url(urljoin(current,location))
    text=" ".join(chunks)[:12000]
    return {"website_url":url,"extracted":{"company_name":None,"industry":None,"description":text[:2000] or None,"products_services":None},"uncertain_fields":["company_name","industry","products_services","location","contact_details","logo","brand_colors","target_audience","brand_tone","preferred_language","social_media_goals"],"source_pages":1}

def output(p): return {f:getattr(p,f) for f in FIELDS}|{"id":str(p.id),"onboarding_method":p.onboarding_method,"completion_status":p.completion_status,"created_at":p.created_at,"updated_at":p.updated_at}
def get(db,owner):
    p=db.scalar(select(BusinessProfile).where(BusinessProfile.owner_user_id==owner)); return output(p) if p else {"profile":None,"completion_status":"incomplete"}
def save(db,owner,data,method):
    if not data.get("company_name","").strip(): raise HTTPException(422,"company_name is required.")
    p=db.scalar(select(BusinessProfile).where(BusinessProfile.owner_user_id==owner))
    if not p: p=BusinessProfile(owner_user_id=owner); db.add(p)
    for f in FIELDS:
        if f in data: setattr(p,f,data[f])
    p.onboarding_method=method; p.completion_status="complete"; p.updated_at=datetime.now(timezone.utc); db.commit(); db.refresh(p); return output(p)
