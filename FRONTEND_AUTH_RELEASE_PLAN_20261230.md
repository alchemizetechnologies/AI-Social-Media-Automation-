# Frontend authentication controlled release plan

Preparation only. No deployment, migration, credential change, Meta request, worker activation, commit, or push has occurred.

Corrected candidate image: `backend-backend:release-candidate-20261230-frontend-auth-v2` (`sha256:9572d85aefb72472ad1b15646a139269a8cfc409f80e3ce690c82baa1de406b0`).

Base image to preserve as rollback:

`backend-backend:release-candidate-20261229-facebook-oauth-safety`

Expected rollback digest:

`sha256:8e35775a485b3152f141f08b603e9d72e73f85bec6531bc6d8d441f4fcc2a0df`

## Required production configuration

Set these values through protected deployment configuration, never source control or frontend configuration:

- `FRONTEND_OAUTH_SUCCESS_URL=https://<approved-frontend-origin>/social-ui/`
- `FRONTEND_OAUTH_ERROR_URL=https://<approved-frontend-origin>/social-ui/?auth_error=1`
- `FRONTEND_OAUTH_ALLOWED_REDIRECT_URLS` containing exactly those two URLs and no others

The approved frontend origin must be HTTPS and must exactly match the browser origin and Vite proxy origin. The backend callback registered with Meta remains the backend HTTPS callback; the frontend success/error URLs are post-callback redirects and are not Meta callback URLs.

## Backend-only startup

After the reviewed image is built and digest-pinned, start only the backend:

`docker compose -f docker-compose.yml -f docker-compose.frontend-auth-release.override.yml up -d --no-deps --no-build backend`

This must not start migration, database, scheduler, publishing, metrics, reconciliation, or Lead Capture services.

## Rollback

Stop/recreate only the backend with the preserved OAuth-safety override and rollback image. Do not run migrations or restore credentials:

`docker compose -f docker-compose.yml -f docker-compose.facebook-oauth-safety.override.yml up -d --no-deps --no-build backend`

Rollback is backend-image/configuration selection only; database records, sessions, credentials, connected accounts, posts, media, and publishing history remain untouched.
