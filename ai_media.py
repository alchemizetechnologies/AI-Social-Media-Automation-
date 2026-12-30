import ipaddress, os, socket, tempfile, subprocess
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
from media_storage import get_media_storage_dir, MAX_IMAGE_BYTES
from PIL import Image
from io import BytesIO

class AIMediaError(Exception): pass
def _public_host(host):
    try: return all(ipaddress.ip_address(x).is_global for x in socket.gethostbyname_ex(host)[2])
    except (OSError, ValueError): return False
def download_image(url, deterministic_key=None):
    p=urlsplit(url)
    if p.scheme != "https" or not p.hostname or not _public_host(p.hostname): raise AIMediaError("Provider media URL is not a permitted public HTTPS destination.")
    req=Request(url,headers={"Accept":"image/png,image/jpeg"})
    with urlopen(req,timeout=20) as response:
        if response.geturl()!=url: raise AIMediaError("Provider media redirect was not permitted.")
        if response.headers.get_content_type() not in {"image/png","image/jpeg"}: raise AIMediaError("Provider media is not an image.")
        data=response.read(MAX_IMAGE_BYTES+1)
    if len(data)>MAX_IMAGE_BYTES or not (data.startswith(b"\x89PNG\r\n\x1a\n") or data.startswith(b"\xff\xd8\xff")): raise AIMediaError("Provider media failed image validation.")
    try:
        with Image.open(BytesIO(data)) as image: image.verify(); width,height=image.size
    except Exception as exc: raise AIMediaError("Provider media is not a decodable image.") from exc
    if width < 1 or height < 1 or width*height > 25_000_000: raise AIMediaError("Provider image dimensions exceed limits.")
    root=get_media_storage_dir(); root.mkdir(parents=True,exist_ok=True)
    suffix=".png" if data.startswith(b"\x89PNG") else ".jpg"; key=(deterministic_key or os.urandom(16).hex())+suffix; target=root/key
    fd,tmp=tempfile.mkstemp(dir=root,prefix=".ai-",suffix=suffix); os.close(fd)
    try:
        Path(tmp).write_bytes(data); os.replace(tmp,target)
    finally:
        if os.path.exists(tmp): os.unlink(tmp)
    return key, len(data), "image/png" if suffix==".png" else "image/jpeg", data

def download_video(url, deterministic_key=None):
    p=urlsplit(url)
    if p.scheme != "https" or not p.hostname or not _public_host(p.hostname): raise AIMediaError("Provider media URL is not a permitted public HTTPS destination.")
    req=Request(url,headers={"Accept":"video/mp4"})
    with urlopen(req,timeout=30) as response:
        if response.geturl()!=url or response.headers.get_content_type() != "video/mp4": raise AIMediaError("Provider media response is not a permitted MP4 video.")
        data=response.read(100*1024*1024+1)
    if len(data)>100*1024*1024 or not data.startswith(b"\x00\x00\x00"): raise AIMediaError("Provider video failed container validation.")
    root=get_media_storage_dir(); root.mkdir(parents=True,exist_ok=True); key=(deterministic_key or os.urandom(16).hex())+".mp4"; target=root/key
    fd,tmp=tempfile.mkstemp(dir=root,prefix=".ai-",suffix=".mp4"); os.close(fd)
    try:
        Path(tmp).write_bytes(data)
        probe=subprocess.run([os.getenv("INSTAGRAM_AUTO_SYNC_FFPROBE_PATH","ffprobe"),"-v","error","-select_streams","v:0","-show_entries","stream=codec_type,width,height","-of","json",tmp],capture_output=True,text=True,timeout=15)
        if probe.returncode != 0 or '"codec_type": "video"' not in probe.stdout: raise AIMediaError("Provider video failed FFprobe validation.")
        os.replace(tmp,target)
    finally:
        if os.path.exists(tmp): os.unlink(tmp)
    return key,len(data),"video/mp4",data
