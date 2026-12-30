# Frontend authentication correction

## Browser contract

The frontend route is `/social-ui/`. The backend never places provider tokens or session credentials in the redirect URL.

1. Navigate the browser to `/auth/facebook/login`; do not call it with `fetch`.
2. Meta returns to the registered backend callback `/auth/facebook/callback`.
3. The backend creates the existing host-only session and CSRF cookies, then returns `303` to the exact configured `FRONTEND_OAUTH_SUCCESS_URL`.
4. The frontend calls `GET /auth/csrf` with `credentials: "include"`; the endpoint requires the session and returns only the CSRF token with `Cache-Control: no-store`.
5. Unsafe API calls use `credentials: "include"` and `X-CSRF-Token` equal to the returned CSRF token. GET requests do not send the CSRF header.

`FRONTEND_OAUTH_SUCCESS_URL` and `FRONTEND_OAUTH_ERROR_URL` must both be members of the exact server-side `FRONTEND_OAUTH_ALLOWED_REDIRECT_URLS` set. Arbitrary query-string redirect targets are rejected. Production URLs must use HTTPS. HTTP is permitted only for explicitly allowlisted localhost development URLs.

## Same-origin Vite development proxy

Use the frontend origin for browser navigation and API calls, and proxy backend paths to the local backend:

```ts
// vite.config.ts
export default {
  server: {
    proxy: {
      "/auth": "http://127.0.0.1:8001",
      "/integrations": "http://127.0.0.1:8001",
      "/campaigns": "http://127.0.0.1:8001",
      "/publishing": "http://127.0.0.1:8001",
      "/leads": "http://127.0.0.1:8001",
      "/monitoring": "http://127.0.0.1:8001",
      "/analytics": "http://127.0.0.1:8001",
      "/auth/csrf": "http://127.0.0.1:8001"
    }
  }
}
```

The browser uses relative URLs such as `/auth/facebook/login` and `/campaigns`; every `fetch` uses `credentials: "include"`. Do not assume that Secure cookies work on an HTTP cross-origin `localhost`/`127.0.0.1` pairing. Verify cookie behavior in the target browser. If rejected, use an HTTPS local frontend/backend origin or the same-origin proxy with a browser-supported secure localhost setup.

## Isolated customer

Use a dedicated disposable test database and a generated non-admin internal user. Seed only owner-bound sample campaign, post, lead, media, and dashboard rows through the approved fixture/authentication mechanism. Never use production credentials, hardcoded passwords, or provider tokens. Verify that the customer can access only its own protected records.

## Final validation gate

This backend workspace does not contain a Vite frontend, browser automation tool, or running isolated PostgreSQL test database. The following manual validation is therefore required before controlled deployment:

1. Start a disposable PostgreSQL database using a dedicated database name and generated test-only credentials. Do not point it at production and do not reuse provider credentials.
2. Apply only the existing test schema/fixture path in that disposable database. Create two generated non-admin internal users, then seed campaigns, posts, leads, media, and dashboard rows with owner-specific foreign keys.
3. Start the backend against that database with `FRONTEND_OAUTH_SUCCESS_URL=http://localhost:5173/social-ui/`, `FRONTEND_OAUTH_ERROR_URL=http://localhost:5173/social-ui/?auth_error=1`, and an exact matching `FRONTEND_OAUTH_ALLOWED_REDIRECT_URLS` value. Do not configure Meta credentials for this mocked run.
4. Start the frontend at `http://localhost:5173` with the proxy above. Navigate to `/auth/facebook/login` through the browser; do not use XHR.
5. Complete the mocked OAuth callback and confirm a `303` to `/social-ui/`, `__Host-backend_session` with `Secure; HttpOnly; SameSite=Lax; Path=/`, and readable `__Host-backend_csrf` with `Secure; SameSite=Lax; Path=/`. Confirm the browser actually stores and sends the cookies; do not infer this from response headers.
6. Call `/auth/csrf` and confirm HTTP 200, `Cache-Control: no-store`, and no session/provider token in the response. Call `/campaigns` and confirm HTTP 200 for the first customer. Repeat as the second customer and confirm the first customer’s campaign, post, lead, media, and dashboard IDs return 404/empty owner-scoped results.
7. Submit one CSRF-protected non-production mutation and confirm success with the returned token; repeat without the header and with a mismatched token and confirm HTTP 403.
8. Record browser DevTools evidence for request Origin, credentialed cookies, CORS `Access-Control-Allow-Origin` matching `http://localhost:5173`, `Access-Control-Allow-Credentials: true`, and the absence of provider tokens.

Until this isolated database and browser run are available, session recognition, Secure-cookie behavior, protected Campaign access, and owner isolation remain unverified. No live Meta request is part of this validation.
