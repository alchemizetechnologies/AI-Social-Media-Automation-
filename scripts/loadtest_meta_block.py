"""Process-level Meta network kill switch for the isolated API."""
import socket

_blocked = {"graph.facebook.com", "graph-video.facebook.com", "www.facebook.com", "api.instagram.com"}
_original_getaddrinfo = socket.getaddrinfo
_original_create_connection = socket.create_connection

def _guard_name(host):
    return str(host or "").casefold().rstrip(".") in _blocked

def guarded_getaddrinfo(host, *args, **kwargs):
    if _guard_name(host):
        raise OSError("Meta network blocked by isolated load-test policy")
    return _original_getaddrinfo(host, *args, **kwargs)

def guarded_create_connection(address, *args, **kwargs):
    if address and _guard_name(address[0]):
        raise OSError("Meta network blocked by isolated load-test policy")
    return _original_create_connection(address, *args, **kwargs)

socket.getaddrinfo = guarded_getaddrinfo
socket.create_connection = guarded_create_connection
