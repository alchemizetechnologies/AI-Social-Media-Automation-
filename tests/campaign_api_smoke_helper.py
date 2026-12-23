import json
import os
import socket
import sys
import ast
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

def url(role):
    user = "postgres" if role == "admin" else "campaign_test_runtime"
    return f"postgresql+psycopg://{user}@127.0.0.1:55432/socialmedia_campaign_test"


def create_session(path):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from facebook_oauth import FacebookProfile, backend_session_id_hash, create_backend_session
    from models import BackendSessionRecord, User, UserIdentity
    owner = str(uuid4())
    subject = "facebook:campaign-api-smoke-" + uuid4().hex
    profile = FacebookProfile(user_id=subject, user_name="Synthetic Campaign Smoke",
                              authority="synthetic", subject=subject)
    token, csrf, session_id, expires = create_backend_session(profile, owner)
    engine = create_engine(url("runtime"), hide_parameters=True)
    with Session(engine) as db:
        db.add(User(id=owner))
        db.add(UserIdentity(user_id=owner, provider="facebook", authority="synthetic", subject=subject))
        db.add(BackendSessionRecord(
            session_id_hash=backend_session_id_hash(session_id), user_id=subject,
            internal_user_id=owner,
            expires_at=datetime.fromtimestamp(expires, timezone.utc)))
        db.commit()
    Path(path).write_text(json.dumps({"owner": owner, "session": token, "csrf": csrf}), encoding="utf-8")


def cleanup(path):
    from sqlalchemy import create_engine, text
    data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    owner = data["owner"]
    engine = create_engine(url("admin"), hide_parameters=True)
    with engine.begin() as db:
        for table, column in (("campaign_posts", "owner_user_id"),
                              ("campaigns", "owner_user_id"),
                              ("publishing_destinations", "owner_user_id"),
                              ("publishing_groups", "owner_user_id"),
                              ("posts", "owner_user_id"),
                              ("media_assets", "owner_user_id"),
                              ("instagram_account_credentials", "internal_user_id"),
                              ("instagram_business_connections", "internal_user_id"),
                              ("facebook_page_credentials", "internal_user_id"),
                              ("backend_sessions", "internal_user_id"),
                              ("user_identities", "user_id"),
                              ("users", "id")):
            db.execute(text(f"delete from {table} where {column} = :owner"), {"owner": owner})


def probe_meta_block():
    import loadtest_meta_block
    try:
        loadtest_meta_block.guarded_getaddrinfo("graph.facebook.com", 443)
    except OSError as exc:
        if "meta network blocked by isolated load-test policy" in str(exc).casefold():
            print("META_BLOCKED_OK")
            return 0
        return 2
    except Exception:
        return 2
    return 1


def route_manifest(paths):
    routes = {}
    for filename, prefix in paths:
        tree = ast.parse(Path(filename).read_text(encoding="utf-8-sig"), filename=str(filename))
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for decorator in node.decorator_list:
                if not isinstance(decorator, ast.Call) or not isinstance(decorator.func, ast.Attribute):
                    continue
                method = decorator.func.attr.upper()
                if method not in {"GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"} or not decorator.args:
                    continue
                if not isinstance(decorator.args[0], ast.Constant) or not isinstance(decorator.args[0].value, str):
                    continue
                excluded = any(keyword.arg == "include_in_schema" and isinstance(keyword.value, ast.Constant)
                               and keyword.value.value is False for keyword in decorator.keywords)
                if excluded:
                    continue
                suffix = decorator.args[0].value
                path = prefix.rstrip("/") if not suffix else prefix.rstrip("/") + "/" + suffix.lstrip("/")
                routes.setdefault(path, set()).add(method)
    return {path: sorted(methods) for path, methods in sorted(routes.items())}


def http_smoke(base, session_path, baseline_path, campaign_path):
    from http.cookiejar import CookieJar
    from urllib.error import HTTPError, URLError
    from urllib.request import build_opener, HTTPCookieProcessor, Request
    session = json.loads(Path(session_path).read_text(encoding="utf-8-sig"))
    jar = CookieJar()
    opener = build_opener(HTTPCookieProcessor(jar))
    def call(path, method="GET", cookies=None, csrf=None, payload=None):
        if cookies:
            for name, value in cookies.items():
                from http.cookiejar import Cookie
                jar.set_cookie(Cookie(0, name, value, None, False, "127.0.0.1", True, False, "/", True, False, None, False, None, None, {}))
        headers = {"Accept": "application/json"}
        if cookies:
            headers["Cookie"] = "; ".join(f"{name}={value}" for name, value in cookies.items())
        if csrf:
            headers["X-CSRF-Token"] = csrf
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        if data is not None:
            headers["Content-Type"] = "application/json"
        request = Request(base + path, data=data, headers=headers, method=method)
        try:
            with opener.open(request, timeout=10) as response:
                return response.status, response.read().decode("utf-8", "replace")
        except HTTPError as exc:
            return exc.code, exc.read().decode("utf-8", "replace")
        except URLError as exc:
            raise RuntimeError(f"transport failure for {path}: {exc}") from exc
    def check(name, path, expected, **kwargs):
        status, body = call(path, **kwargs)
        print(f"HTTP {kwargs.get('method', 'GET')} {name} expected={expected} actual={status}")
        if status != expected:
            raise RuntimeError(f"{name}: expected {expected}, got {status}: {body[:256]}")
        return body
    check("health", "/", 200)
    check("swagger", "/docs", 200)
    check("redoc", "/redoc", 200)
    openapi = json.loads(check("openapi", "/openapi.json", 200))
    baseline = json.loads(Path(baseline_path).read_text(encoding="utf-8-sig"))
    campaign = json.loads(Path(campaign_path).read_text(encoding="utf-8-sig"))
    for manifest in (baseline, campaign):
        for path, methods in manifest.items():
            if path not in openapi["paths"]:
                raise RuntimeError(f"OpenAPI route missing: {path}")
            for method in methods:
                if method.lower() not in openapi["paths"][path]:
                    raise RuntimeError(f"OpenAPI method missing: {method} {path}")
    check("unauthenticated campaigns", "/campaigns", 401)
    cookies = {"__Host-backend_session": session["session"], "__Host-backend_csrf": session["csrf"]}
    check("authenticated campaign read", "/campaigns", 200, cookies=cookies)
    body = {"name": "synthetic-smoke", "start_date": "2027-01-01T00:00:00Z", "end_date": "2027-02-01T00:00:00Z"}
    check("missing CSRF", "/campaigns", 403, method="POST", cookies={"__Host-backend_session": session["session"]}, payload=body)
    check("mismatched CSRF", "/campaigns", 403, method="POST", cookies=cookies, csrf="mismatch", payload=body)
    check("valid CSRF campaign create", "/campaigns", 200, method="POST", cookies=cookies, csrf=session["csrf"], payload=body)
    print("HTTP_SMOKE_OK")


if __name__ == "__main__":
    if sys.argv[1:] == ["probe"]:
        raise SystemExit(probe_meta_block())
    if len(sys.argv) == 6 and sys.argv[1] == "http":
        http_smoke(sys.argv[2], sys.argv[3], sys.argv[4], sys.argv[5])
        raise SystemExit(0)
    if len(sys.argv) >= 3 and sys.argv[1] == "manifest":
        specs = []
        for item in sys.argv[2:]:
            filename, prefix = item.split("|", 1)
            specs.append((filename, prefix))
        print(json.dumps(route_manifest(specs), sort_keys=True))
        raise SystemExit(0)
    if len(sys.argv) != 3 or sys.argv[1] not in {"create", "cleanup"}:
        raise SystemExit("usage: campaign_api_smoke_helper.py probe|manifest file|prefix ...|create|cleanup session.json")
    try:
        (create_session if sys.argv[1] == "create" else cleanup)(sys.argv[2])
    except Exception as exc:
        print(f"SMOKE_{sys.argv[1].upper()}_FAILED: {type(exc).__name__}", file=sys.stderr)
        raise SystemExit(1)
