# Phase 5.2 security operations

## Verification status

The verified release test command is `python -m pytest tests --ignore=tests/test_backend_supervisor.py -q --tb=short`.

It completed with **535 passed, 104 skipped and 257 subtests passed**. The supervisor suite was excluded because of unresolved Windows process and log-handle cleanup issues.

Fresh Facebook video Post 52 published successfully in one attempt with no error. Fresh Instagram Auto Sync Post 53 published successfully in one attempt with no error. All six backend services remained running during verification. These results do not establish long-term worker stability or automatic restart recovery.

## Resource controls

`MAX_REQUEST_BODY_BYTES` defaults to 2 MiB. `MAX_UPLOAD_REQUEST_BODY_BYTES` defaults to 301,048,576 bytes (300,000,000 bytes plus multipart overhead). The ASGI middleware enforces the byte count while receiving the body, including chunked multipart requests; the existing per-file image, video and Reel validation remains in force. Upload requests are additionally limited to two concurrent requests per API process. Each owner's media quota defaults to 2 GiB (`MEDIA_STORAGE_QUOTA_BYTES`). Upload and Auto Sync registration serialize quota checks by locking that owner's existing `users` row until commit; this needs no schema change and prevents concurrent quota overshoot across processes using the same PostgreSQL database.

User-scoped sliding-window defaults are 5 uploads, 8 media inspections, 10 OAuth operations and 12 publishing operations per minute. Upload ingress also has an 8-per-minute client-IP limit before multipart parsing. Expensive operations are limited to two media inspections and one media import per process. These rate and semaphore limits are in memory and multiply across API/worker processes and hosts; use a shared limiter/semaphore (such as Redis) for a global bound. IP ingress uses the socket peer address; configure trusted proxy handling at the edge rather than trusting arbitrary forwarded headers.

## Database connection budget

The engine uses `DB_POOL_SIZE=10`, `DB_MAX_OVERFLOW=5`, `DB_POOL_TIMEOUT_SECONDS=30`, `DB_POOL_RECYCLE_SECONDS=1800` and `DB_POOL_PRE_PING=1` by default. Pools are per process. The backend has one API plus five database-using worker processes (publishing scheduler, Facebook video, Facebook Reel, Instagram video and Instagram Auto Sync), so the maximum is `(10 + 5) * 6 = 90` connections. Against PostgreSQL `max_connections=100`, that leaves 10 connections for administration and other clients. With 100 concurrent DB-bound requests, at most 15 checkouts occur in the API process; the remaining requests wait up to 30 seconds. If each worker also uses its full pool, the total remains 90. Every added process adds up to 15; reduce the per-process settings if the PostgreSQL limit is lower or other applications share it.

## Meta media delivery

## Worker startup and controlled restart

The automatic backend supervisor is not production-approved. The six backend services currently run using separate persistent terminals with explicit environment configuration: API, publishing scheduler, Facebook video worker, Facebook Reel worker, Instagram video worker and Instagram Auto Sync worker. Each process has its own PostgreSQL pool; do not run duplicate schedulers or workers without recalculating the connection budget and shared rate limits.

Long-term worker stability and automatic restart recovery remain unverified. Monitor each terminal's logs and use an approved production process manager only after separate operational validation.

For a controlled deployment restart, drain API traffic, stop workers, deploy reviewed files and migrations through the normal migration system, start each worker once, then restore API traffic and verify health, queue claims and logs. This report does not perform that restart.

Clients must retain the secure backend session cookie and send its CSRF value in `X-CSRF-Token` for state-changing cookie-authenticated requests. Handle owner-scoped 401/403/404/409/413/429/503 responses explicitly. In-process rate limits and semaphores are not global across hosts; production requires shared enforcement for fleet-wide bounds.

Existing public image delivery remains unchanged so Meta can fetch media for publishing. For private previews, prefer an additive signed URL endpoint with short expiry and audience/path binding. Do not put expiring signed URLs into existing publishing payloads until Meta fetch timing, retries and any URL refresh flow are verified; preserve stable Meta-fetchable URLs for current publishing behavior.

## Encryption key recovery and rotation

No existing key is changed by this phase. Keep encrypted database backups and the matching encryption keys in separate, access-controlled recovery storage. Before rotating a credential-encryption key, implement a versioned dual-key reader: back up the database and old key, pause credential writers, decrypt each stored credential with the old key and existing associated data, re-encrypt with the new key, verify counts and test decrypts, then switch the active key. Retain the old key in restricted recovery storage until restore and rollback windows expire. Rotate the session signing key separately because it invalidates sessions. Never place keys in source control or logs. Do not rotate keys until the application's encryption format supports the staged migration.

## Release inventory

Required untracked Phase 3–5 application files to include in a reviewed release are `facebook_reel_api.py`, `facebook_reel_worker.py`, `instagram_auto_sync.py`, `instagram_auto_sync_worker.py`, `instagram_media_discovery.py`, `instagram_media_import.py`, `instagram_sync_dispatch.py`, `instagram_sync_pipeline.py`, `media_executables.py`, `media_quota.py`, `media_resource_limits.py`, `publishing.py`, `publishing_scheduler.py`, `rate_limiting.py`, `reel_compatibility.py` and `request_security.py`. The corresponding reviewed PostgreSQL migration files are `migrations/postgres/013_add_unified_publishing.sql`, `014_add_facebook_reel_jobs.sql` and `015_add_instagram_auto_sync.sql`; they are release artifacts but must still be applied only through the deployment migration process. Include relevant automated tests and feature documentation after review.

The untracked review/test artifacts in this checkout are `INSTAGRAM_AUTO_SYNC.md`, `SECURITY_OPERATIONS.md`, `tests/test_facebook_reel_offline.py`, `tests/test_facebook_reel_postgres.py`, `tests/test_facebook_reel_worker.py`, `tests/test_instagram_auto_sync.py`, `tests/test_instagram_auto_sync_postgres.py`, `tests/test_instagram_media_normalization.py`, `tests/test_instagram_sync_dispatch.py`, `tests/test_instagram_sync_pipeline.py`, `tests/test_publishing_groups.py`, `tests/test_publishing_scheduler.py`, `tests/test_reel_mp4.py`, `tests/test_security_hardening.py` and `tests/test_security_load_postgres.py`. `tests/run_instagram_publishing_postgres.ps1` is the restricted-schema runner for those PostgreSQL checks. Package tests and docs with the reviewed source release as appropriate; the restricted PostgreSQL test files are verification artifacts, not runtime dependencies.

`.env` and `.env.*` (except the safe `.env.example` template), logs, `uploaded_media/` and the local `Aurora-Drift-12s.mp4` fixture are excluded from Git. Keep temporary media and logs out of release archives and source control; review `git status` before packaging so locally generated fixtures are not shipped.
