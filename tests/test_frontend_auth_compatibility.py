import json
from types import SimpleNamespace

from authentication import AuthenticatedUser
import main


def test_csrf_response_header_and_cors_frontend_compatibility():
    response = main.csrf_token(
        SimpleNamespace(cookies={main.BACKEND_CSRF_COOKIE: "csrf-test"}),
        AuthenticatedUser("facebook:test", "Test", "11111111-1111-4111-8111-111111111111", "session"),
    )
    assert response.headers["X-CSRF-Token"] == "csrf-test"
    assert response.headers["Cache-Control"] == "no-store"
    cors = next(m for m in main.app.user_middleware if m.cls.__name__ == "CORSMiddleware")
    assert "ngrok-skip-browser-warning" in cors.kwargs["allow_headers"]
    assert "X-CSRF-Token" in cors.kwargs["expose_headers"]
