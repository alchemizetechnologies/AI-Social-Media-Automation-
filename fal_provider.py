"""Minimal fal.ai queue adapter. It never logs FAL_KEY or provider payload secrets."""
import json, os
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

class FalProviderError(Exception): pass
def parse_image_results(payload):
    if not isinstance(payload, dict) or not isinstance(payload.get("images"), list) or not payload["images"]: raise FalProviderError("fal.ai returned no image results.")
    results=[]
    for image in payload["images"]:
        if not isinstance(image, dict) or not isinstance(image.get("url"), str) or not image["url"].startswith("https://"): raise FalProviderError("fal.ai returned a malformed image result.")
        content_type=image.get("content_type") or "image/jpeg"
        if content_type not in {"image/png","image/jpeg"}: raise FalProviderError("fal.ai returned an unsupported image format.")
        results.append({"url":image["url"],"content_type":content_type})
    return results
def parse_video_results(payload):
    if not isinstance(payload, dict): raise FalProviderError("fal.ai returned an invalid video response.")
    raw = payload.get("videos") or payload.get("video") or payload.get("outputs")
    if isinstance(raw, dict): raw=[raw]
    if not isinstance(raw, list) or not raw: raise FalProviderError("fal.ai returned no video results.")
    results=[]
    for item in raw:
        url = item.get("url") if isinstance(item, dict) else item
        if not isinstance(url,str) or not url.startswith("https://"): raise FalProviderError("fal.ai returned a malformed video result.")
        content_type = item.get("content_type","video/mp4") if isinstance(item,dict) else "video/mp4"
        if content_type != "video/mp4": raise FalProviderError("fal.ai returned an unsupported video format.")
        results.append({"url":url,"content_type":content_type})
    return results
class FalProvider:
    def __init__(self, base_url="https://queue.fal.run"):
        self.key=os.getenv("FAL_KEY","").strip(); self.base_url=base_url.rstrip("/")
        if not self.key: raise FalProviderError("fal.ai is not configured.")
    def submit(self, model, arguments):
        req=Request(f"{self.base_url}/{model}", data=json.dumps(arguments).encode(), headers={"Authorization":f"Key {self.key}","Content-Type":"application/json"}, method="POST")
        try:
            with urlopen(req, timeout=15) as response: return json.loads(response.read())
        except (HTTPError, URLError, TimeoutError, OSError) as exc: raise FalProviderError("fal.ai submission failed.") from exc
    def upload_image(self, data, content_type):
        """Upload bytes through fal's official CDN client; never accepts a caller URL."""
        try:
            import fal_client
            return fal_client.upload(data, content_type)
        except Exception as exc:
            raise FalProviderError("fal.ai input image upload failed.") from exc
    def status(self, model, request_id):
        req=Request(f"{self.base_url}/{model}/requests/{request_id}/status",headers={"Authorization":f"Key {self.key}"})
        try:
            with urlopen(req, timeout=15) as response: return json.loads(response.read())
        except (HTTPError, URLError, TimeoutError, OSError) as exc: raise FalProviderError("fal.ai status check failed.") from exc
    def result(self, model, request_id):
        req=Request(f"{self.base_url}/{model}/requests/{request_id}",headers={"Authorization":f"Key {self.key}"})
        try:
            with urlopen(req, timeout=15) as response: return json.loads(response.read())
        except (HTTPError, URLError, TimeoutError, OSError) as exc: raise FalProviderError("fal.ai result retrieval failed.") from exc
