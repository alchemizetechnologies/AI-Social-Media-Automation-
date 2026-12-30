# Handover readiness — 29 December 2026

## Verified

| Area | Evidence |
|---|---|
| Facebook Story automatic scheduling | Accepted and frozen: claim, mocked submission/verification, published destination/post/group, history, timestamps/expiry, duplicate prevention |
| Facebook Reel lifecycle | Successful isolated lifecycle preserved |
| Story PostgreSQL regression | 23 previously passed tests preserved; not rerun |
| Focused AI/Campaign/Leads/Monitoring/Dashboard/Library checks | 73 passed, 29 subtests passed |
| PostgreSQL isolation | `pg-integration-20261228c`, port 55432, disposable databases verified |

## Focused test command

```text
pytest -q tests/test_ai_generation.py tests/test_ai_video.py tests/test_ai_reel_story.py tests/test_campaign_api.py tests/test_lead_management.py tests/test_social_monitoring.py tests/test_analytics_dashboard.py tests/test_media_features.py
```

Result: `73 passed, 29 subtests passed`.

## Frontend contract comparison

`scripts/compare_frontend_openapi.py` compared 13 integration documents against `.openapi-deployed.json` (76 paths). It found 12 unmatched references:

- `/media` references in AI Reel/Story and complete integration documentation.
- Calendar/Story docs use `{publishing_group_id}` or `{group_id}`, while the deployed contract uses `{id}`.
- Monitoring docs reference `/monitoring`; deployed routes are `/monitoring/accounts`, `/monitoring/posts`, `/monitoring/summary`, and `/monitoring/posts/{destination_id}`.

The comparator now normalizes equivalent path parameter names and ignores valid route prefixes. Remaining genuine mismatches: none.

Documentation corrections applied: publishing path parameters now use `{id}`, monitoring introductory route text now names the deployed subroutes, and valid `/media/...` references are recognized.

## Additional focused verification

- AI Quota / Campaign Optimization / Scheduling Calendar: `10 passed, 10 skipped`.
- Skips are environment-gated PostgreSQL checks; no production database was used.
- Previously recorded Customer Admin, onboarding, Campaign Budget, Leads, Monitoring, Dashboard, and Library evidence remains preserved from the focused 73-test run.
- Re-attempting the 10 PostgreSQL-gated checks against `isolated_worker_test` remained `10 skipped`; their harnesses require their own dedicated database/flags and were not force-enabled against an incompatible schema.

## Historical regression analysis

- The last committed Facebook Video implementation is `afa4437` (publishing and reconciliation hardening); current uncommitted changes add controlled destination filtering, Facebook eligibility gating, and diagnostic dispatch changes.
- The historical implementation already used the same scheduler asset URL validation and `_prepare_facebook_video_job()` handoff. No evidence-supported regression was demonstrated by the available source comparison.
- The current Video failure remains pre-job and pre-provider; it is not justified to revert scheduler or credential changes.
- Instagram Story uses a newer scheduler-owned Story adapter path; its current `publishing_failed` result has not yielded a synchronous exception trace, so no application correction was made.

## Unresolved blockers

- Instagram Story: fresh scheduler run ends in `publishing_failed`; synchronous traceback capture is still required.
- Facebook Video Feed: fresh lifecycle ends before Video job creation/provider request; exact originating exception remains unconfirmed.

## Final synchronous Instagram evidence

Foreground `pdb` execution captured the original failure before translation:

```text
fastapi.exceptions.HTTPException: 409: {
  'code': 'instagram_account_ineligible',
  'message': 'Instagram account eligibility is not verified.'
}
```

Origin: `instagram_story_eligibility.py:42`, called by `story_validation.py:78`, from `publishing_scheduler.py:482`.

Confirmed defect: the fresh synthetic Instagram credential fixture omitted operator eligibility fields. The fixture now provisions `confirmed_business`, `operator_instagram_settings`, verification timestamp, operator, and evidence.

Fresh corrected lifecycle passed:

- Destination `7818071a-5dc9-4243-b7b5-25986039e7d5`
- Scheduler claim: passed
- Provider calls: container submission passed
- Destination/post: `published`
- Story status: `published`
- Group completion: passed
- Published: `2026-12-29 04:47:24 UTC`
- Expiry: `2026-12-30 04:47:24 UTC`
- Duplicate claim prevention: passed

## Facebook Video synchronous evidence

Direct foreground scheduler execution on fresh destination `af29e147-23dd-4d82-be06-14647cdb656a` reached `_submit()` and `_prepare_facebook_video_job()`.

Original exception before translation:

```text
fastapi.exceptions.HTTPException: 503: "The owner-specific Facebook Page credentials are unavailable."
```

Source: `main.py:4188`, raised after owner/Page credential resolution in `_prepare_facebook_video_job()`.

The failure is fixture-specific: the reused Video seed uses the fixed `process-reel-owner` tenant and an existing credential row whose encrypted token cannot be resolved by the current credential configuration. No application change was justified. The destination remains pending/isolated and was not retried.

## Facebook Video credential fixture correction

The Video fixture now creates a UUID tenant on every run, a unique Page ID, a newly encrypted Page credential using `encrypt_page_access_token()`, and matching eligibility evidence. The application resolver precondition passed without exposing tokens or keys.

Fresh lifecycle evidence after correction:

- Eligibility and claim preconditions: passed.
- Provider submission: passed (`POST /v27.0/<page>/videos`).
- Provider ID persisted: `900000000099001`.
- Verification requests occurred: video status and Page feed lookup both executed.
- Final state: timed out at `destination=submitted`, `post=pending`, `job=processing`.
- Provider calls: 1 POST, 2 GET.

Remaining Video blocker: the mocked provider response does not satisfy the worker's processing-to-published transition; no application change was made. The credential fixture defect is corrected, but the complete lifecycle is not yet verified.

## Facebook Video terminal transition — resolved in isolated fixture

The immediate reconciliation trigger was confirmed as `video_id_conflict` in `facebook_video_worker.py`, persisted with message `The Facebook video ID conflicts with existing publication data; manual reconciliation is required.` The mock reused a fixed provider video ID across fresh tenants. The fixture now generates a unique provider video ID per execution.

Fresh isolated lifecycle result:

- Scheduler claim: passed
- Video job creation: passed
- Provider submission: passed
- Polling and verification: passed
- Job: `published`, phase `complete`
- Destination/post: `published`
- Group completion: passed
- Provider ID: `91798520162150`
- Permalink: persisted
- Lease: released
- Duplicate submission: not observed

The harness emitted a final JSON serialization error while printing a SQLAlchemy Row; the database state above was read independently and confirms the terminal lifecycle completed. This is a harness reporting defect only, not a publishing lifecycle failure.

## AI Quota handover

Created `AI_QUOTA_FRONTEND_HANDOVER.md`. The quota implementation was reviewed and the focused PostgreSQL run produced 9 passing tests before one worker test failed because `ai_worker.SessionLocal` remained bound to the application database while the test fixture used the isolated database. No paid provider call occurred; this is an environment wiring blocker, not a confirmed quota logic defect.

The worker fixture now overrides `ai_worker.SessionLocal` with the isolated session factory and asserts `current_database() = isolated_worker_test`. The single previously failed test passed; the original 9 tests were not rerun. No deployed administrator API exists for per-customer quota allocation; limits use rolling 24-hour and 30-day windows.

## Final Facebook Video/Reel release readiness

The running backend image is `backend-backend`, started 2026-12-29. `facebook_video_worker.py` and `facebook_reel_worker.py` match the local verified source fingerprints; `publishing_scheduler.py` differs, so scheduler-related local corrections require deployment before live testing.

Production/test-only separation: synthetic tenants, encrypted test credentials, mock transports, fresh-destination harnesses, pdb diagnostics, and test reporting fixes are excluded from the production release. Production configuration currently keeps scheduler, Reel worker, Facebook Video submission, and Facebook Video polling disabled.

Migration review: `scripts/docker-migrate.sh` applies migration history idempotently, but migration 019 is explicitly gated by `APPLY_CAMPAIGN_BUDGET_MIGRATION`; the release operator must approve that migration separately. Existing backup artifacts include `backup-video-readiness-20261228.dump` and `backup-video-readiness-final-20261228.dump`.

Approval-gated live plan: prepare one fresh owned Facebook Video and one fresh owned Facebook Reel; allowlist only their destination IDs; verify initial pending state and tenant bindings; enable only the required scheduler/worker flags; submit once; verify provider ID, provider verification, permalink, destination/post/group publication, history, lease release, and duplicate prevention; disable workers immediately; retain database evidence. Do not use quarantined destinations.

Release status: isolated Video and Reel lifecycles are accepted, but live release is **not approved**. Required approvals are deployment of the current scheduler/application candidate, migration review (including 019 if Campaign Budget is included), backup confirmation, and explicit authorization for the two fresh live test posts. Campaign, AI Quota, Library, authentication, and frontend API compatibility must be smoke-checked after deployment.

## Customer Media Library

Created `LIBRARY_FRONTEND_HANDOVER.md`. Focused isolated Library verification produced **24 passed tests and 19 passed subtests** without repeating accepted Campaign, AI Quota, or publishing suites. Verified owner isolation, upload validation, origin filtering, pagination, preview/content retrieval, metadata/hash persistence, storage quota, and media reuse. The deployed API intentionally has no frontend media-delete endpoint; cleanup is internal and active publishing references are protected by the existing ownership/binding model. No deployment is required for the documented Library API surface.

Both failures require direct synchronous preparation/submission tracing before any application correction. No validation was weakened.

## Controlled deployment checklist

1. Apply migrations in order and verify schema identity on the disposable database.
2. Verify tenant-scoped credentials, media ownership, eligibility evidence, and managed media URLs.
3. Keep Facebook Video workers disabled until the lifecycle blocker is resolved.
4. Enable Story scheduling only with controlled destination filtering and mocked-provider verification complete.
5. Run focused smoke checks above, then perform explicit operator-approved live verification.
6. Do not retry quarantined destinations; use fresh synthetic destinations for further diagnostics.

## Final production release preparation — 2026-12-29

- Candidate image: `backend-backend:release-candidate-20261229-fb-video-reel`, ID `sha256:c610cc3369183911d5857fa5d70a822fb7258f115afafb465859ef7234d8641a`.
- Clean staging excluded Git metadata, preserved baselines/backups, caches, logs, test artifacts, and temporary candidate files. No debugging or synthetic fixture files were included.
- Rollback image: `backend-backend:rollback-20261229-current`, ID `sha256:fa98e29007bdc4296dba16851933e2a798eebc868575801ff3fe2db06f75d16a`; current container remains running and workers remain disabled.
- Migration 019 schema is fully present read-only: all three budget tables, columns, checks, composite foreign keys, unique constraints, and indexes match the SQL. It is absent from `docker_migration_history` (018 then 032), so bookkeeping is incomplete; no migration was executed.
- Migration 030’s exact `ck_fb_story_confirmed_id` predicate is present, including the provider-post/ack-metadata verification branch. It is absent from `docker_migration_history`; schema is present but history is incomplete; no migration was executed.
- `backups/production-release-prep-20261229.dump` is a valid custom archive (PGDMP, 318 TOC entries). It restored cleanly into isolated disposable database `release_restore_20261229` with 35 public tables and 22 migration-history rows. Production was not used as a restore target.
- Genuine blockers: operator approval is required before deployment, migration-history reconciliation, worker enablement, or controlled live posts. The candidate is prepared; 019/030 history inconsistency requires an explicit release decision.

## Approved backend-only deployment — 2026-12-29

- Preflight verified the approved candidate ID and preserved rollback ID.
- Normal Compose dependency startup was intentionally bypassed because it would invoke the migration service and could process the unrecorded migration 030. Deployment used `docker compose --env-file .env.docker up -d --no-deps --no-build backend` after tagging the approved candidate as `backend-backend:latest`.
- Running backend image after deployment: `sha256:c610cc3369183911d5857fa5d70a822fb7258f115afafb465859ef7234d8641a`.
- Backend is healthy. Local `/`, `/openapi.json`, and `/docs` returned 200.
- Public ngrok endpoint `https://dandruff-fervor-crunchy.ngrok-free.dev` remained active and `/` plus `/openapi.json` returned 200.
- Database connectivity verified against `socialmedia_docker` as `socialmedia_app`; media volume remained attached. Post-deployment counts: 12 media assets, 20 posts, 20 publishing destinations; 13 media files are present.
- Campaign, AI Quota, and Library representative endpoints resolved and correctly returned 401 without credentials; no 500s occurred. OpenAPI exposes the expected route families.
- Authentication remains Bearer/session-based with CSRF enforcement for state-changing session requests. CORS middleware remains configured in `main.py`; no authentication logic was changed.
- Worker flags remain disabled: scheduler, Reel worker, Facebook Video submission, and Facebook Video polling are all `0`.
- No migration, database, media volume, unrelated service, live post, or quarantined destination was modified.

## Controlled live publishing attempt — 2026-12-29

- Eligibility preflight passed for Page `1476639612199659`; evidence was valid at the start of the attempt.
- Facebook Video Feed: **FAIL/BLOCKED before submission**. Fresh destination `38d7d4a4-77ea-4bc1-854a-4e3307597c77` remained `pending`, with zero attempts, no lease, no Video job, and no provider request. The scheduler failed in global Story-expiry housekeeping while updating an existing Story row that violated `ck_fb_story_confirmed_id` (`story_status=expired` while `story_external_state=confirmed`). This was not the fresh destination and was not retried or modified by this task.
- Facebook Reel: **NOT RUN**. It was intentionally not started after the scheduler safety failure; no Reel destination or provider request was created.
- All controlled publishing workers remain disabled. No migrations, deployment, or accepted isolated tests were repeated.
- Genuine blocker: the deployed scheduler’s global Story housekeeping can abort an allowlisted Video run when it encounters a pre-existing invalid Story row. The fresh live verification requires correction or safe operational isolation of that confirmed application/database-state defect before any live post is attempted.

## Confirmed Story-expiry housekeeping correction — 2026-12-29

- Root cause: `story_lifecycle.expire_stories()` correctly preserves confirmed external evidence and changes only `story_status` from `published` to `expired`. Migration 030’s `ck_fb_story_confirmed_id` incorrectly allowed only `story_status='published'` for confirmed rows, causing the transaction to fail before unrelated Video/Reel claims.
- Minimal correction prepared: ORM `ck_fb_story_confirmed_id` and new migration `035_allow_expired_confirmed_story.sql` allow `published` or `expired` while still requiring the remote Story ID (or the verified provider-post acknowledgement branch), published timestamp, and all existing evidence fields.
- Disposable validation: migration 035 was applied only to `release_restore_20261229`; a confirmed Story was transitioned to `expired` successfully with its confirmed state, provider-post ID, published timestamp, and expiry timestamp intact.
- Focused regression result: `5 passed, 16 deselected` for Story lifecycle/scheduler expiry-focused tests. No full suite or accepted publishing lifecycle was rerun.
- Production status: migration 035 has not been applied, the pending Video destination remains untouched and pending, and no workers were enabled. Deployment plus the narrowly scoped migration are required before resuming controlled live Video/Reel verification.

## Production release preparation for Story-expiry correction — 2026-12-29

- All production publishing worker flags remain disabled.
- Migration 035 was reviewed: it changes only `ck_fb_story_confirmed_id`, allowing confirmed Stories to be `published` or `expired` while retaining provider-ID/verification and publication-timestamp requirements.
- Production history still contains 000–018 and 032–034; 019 and 030 remain absent. The standard `scripts/docker-migrate.sh` runner is therefore unsafe because it would attempt missing migrations, including 030, before 035. No production migration was executed.
- Fresh backup: `backups/production-release-prep-20261229-story-expiry.dump`. It restored successfully to isolated `release_restore_story_expiry_20261229` (35 public tables). Migration 035 was applied only there and the confirmed-expiry transition passed with evidence preserved.
- Rollback-prep tag: `backend-backend:rollback-20261229-story-expiry-prep`, ID `sha256:c610cc3369183911d5857fa5d70a822fb7258f115afafb465859ef7234d8641a`.
- Corrected candidate: `backend-backend:release-candidate-20261229-story-expiry`, ID `sha256:9989c61a353c7aaa88ed6ff81cd3725f096f6dbb41778a7cca750c2d3b9bda29`.
- Mutation boundary: explicit approval is required for a targeted 035-only `psql -f` application and backend-only deployment. Do not invoke the migration service or automatic migration runner.

## Production migration/deployment and live verification result — 2026-12-29

- Migration 035 was applied directly and transactionally with `psql -v ON_ERROR_STOP=1`; no migration-history row was fabricated. Migration 019 and 030 remain unresolved history discrepancies but were not executed.
- Production constraint verification passed: confirmed Stories may be `published` or `expired` while required evidence remains enforced.
- Corrected candidate deployed successfully: `sha256:9989c61a353c7aaa88ed6ff81cd3725f096f6dbb41778a7cca750c2d3b9bda29`; backend healthy and OpenAPI/authentication checks passed.
- Eligibility was refreshed through the supported application resolver and was valid at the start of the live attempt.
- Facebook Video live verification: **FAIL / reconciliation required**. Existing destination `38d7d4a4-77ea-4bc1-854a-4e3307597c77` was automatically claimed, then persisted `status=reconciliation_required`, `error_code=publish_outcome_unknown`; its Video job is `state=reconciliation_required`, `phase=submitting`, `error_code=submission_preflight_invalid`, `error_message= A Facebook request may have been sent without a persisted video ID; manual reconciliation is required.` No manual status change or retry was performed.
- Facebook Reel live verification: **NOT RUN** because Video did not complete with a verified outcome.
- All controlled workers are disabled and the temporary scheduler container was stopped. No Reel destination was created, no quarantined destination was retried, and no further live submission was attempted.

## Read-only production Video root-cause investigation — 2026-12-29

- Preserved backend log snapshot: `logs/production-video-root-cause-20261229.log`.
- The deployed image contains the preflight-before-marker correction. The active path is `facebook_video_worker.py` around the deterministic preflight, followed by `facebook_video_submission.py` `submit_authorized_facebook_video()`; the latter translates any `_PreflightError` into `submission_preflight_invalid` and discards the specific code/detail.
- Synchronous rolled-back invocation of the deployed `_validate_preflight()` identifies the current failed predicate as `post_binding_invalid` with detail `The Facebook video post binding is no longer valid.` The current quarantined post is now `status=reconciliation_required`, so the exact original pre-handler predicate cannot be proven from the persisted row alone; that status is also written by the quarantine handler after translation.
- Both production Video destinations `38d7d4a4-77ea-4bc1-854a-4e3307597c77` and `7eb15b19-107b-437d-a0da-691d860ef27c` have the same terminal pattern: `state=reconciliation_required`, `phase=submitting`, `external_request_started_at` set, `error_code=submission_preflight_invalid`, no persisted Video ID, and no provider permalink.
- Runtime media evidence for destination 38 is valid: owner binding, Page binding, video MIME/type, managed URL, file size 349286, and SHA-256 match the stored asset. The credential is active. The deployed source hash matches the candidate.
- The durable marker proves the worker crossed the external-request boundary; it does not prove Meta received a request. The read-only Meta Page `/videos` query returned 13 existing objects, none created on 2026-12-29 and none attributable to this destination. Therefore no external publication is evidenced, but absence of a provider object cannot prove that no request was attempted.
- Confirmed evidence gap/root cause: the application’s submission adapter translates the original preflight predicate before persisting it, while the quarantine handler changes the post to `reconciliation_required`, destroying the state needed to distinguish the original binding failure from a race after marker commit. No source change was made in this investigation; live retry remains blocked pending a diagnostic-preserving correction and explicit approval.

## Facebook Video diagnostic-preservation correction — 2026-12-29

- Complete sequence confirmed: scheduler claim → `_submit()` changes the post to `pending` and creates the Video job → worker validates preflight → `mark_external_request_started()` commits the marker and changes the job to `processing/submitting` → `submit_authorized_facebook_video()` validates preflight a second time → only after that validation does `_submit_request()` invoke HTTP transport.
- The second validation was the diagnostic-loss boundary. `_PreflightError` was translated to generic `submission_preflight_invalid` with `uncertain=True`, even though no HTTP call had yet occurred.
- Minimal correction: `FacebookVideoSubmissionError` now carries a sanitized `detail`; deterministic `_PreflightError` and local preflight database/configuration failures are classified non-uncertain and preserve their code/detail through the worker’s terminal failure persistence. Transport/provider failures remain conservative and reconciliation-required.
- Focused verification: `7 passed, 1 skipped, 65 deselected` across affected Video submission/worker preflight and external-request-boundary tests.
- Facebook Reel is independent: `facebook_reel_worker.py` does not import or call `facebook_video_submission.py` or `_validate_preflight()`. It has its own credential, media, upload, finish, polling, and verification path. Reel can be verified independently after the Video diagnostic correction is deployed, subject to explicit live-test approval.
- Production status: correction is local only; no deployment, migration, worker enablement, retry, or production destination mutation occurred. One fresh controlled Video verification remains required after deployment; then Reel can proceed independently.

## Facebook Video diagnostic-preservation release preparation — 2026-12-29

- Minimal diff reviewed: the second `_validate_preflight()` runs before `_submit_request()`. Deterministic `_PreflightError` and local preflight failures now return before HTTP transport and preserve sanitized code/detail. Transport, provider, timeout, and response failures remain `uncertain=True` and retain conservative reconciliation behavior.
- No schema change is required for this correction; migration 035 remains already applied.
- Current production image preserved as `backend-backend:rollback-20261229-video-diagnostics-prep`, ID `sha256:9989c61a353c7aaa88ed6ff81cd3725f096f6dbb41778a7cca750c2d3b9bda29`.
- Fresh backup created: `backups/production-release-prep-20261229-video-diagnostics.dump` (191173 bytes). The previously verified restore remains available; this fresh backup has not been restored yet because no deployment mutation has occurred.
- Clean candidate built: `backend-backend:release-candidate-20261229-video-diagnostics`, ID `sha256:ef8e9567421f357c485ac4dac5ce2194d552ba0ec98ff14c252fad54ce50bf22`. Build context excluded temporary candidate files, tests, logs, Git metadata, secrets, and backup directories; migration 035 is included as source but will not be executed automatically.
- Current backend remains healthy on the prior image and all production publishing workers remain disabled.
- Approval required before deployment. Proposed command: `docker tag backend-backend:release-candidate-20261229-video-diagnostics backend-backend:latest; docker compose --env-file .env.docker up -d --no-deps --no-build backend`.

## Deployed Video diagnostic correction and controlled live results — 2026-12-29

- Candidate deployed successfully: `sha256:ef8e9567421f357c485ac4dac5ce2194d552ba0ec98ff14c252fad54ce50bf22`; backend healthy, OpenAPI returned 200, unauthenticated Campaign API returned 401, database/data/media checks passed, and workers were disabled after testing.
- Eligibility was refreshed automatically through the supported resolver and was valid before live testing.
- Fresh Facebook Video destination: `bf63d13c-8043-4c89-8808-785b20d3d5f0`.
- Facebook Video result: **FAIL**. It was claimed once and entered `reconciliation_required`; no provider ID, permalink, or publication was persisted. Preserved diagnostic: `submission_preflight_invalid`; detail: `Facebook video submission preflight could not be completed.` No retry was attempted. The failure occurred before `_submit_request()` transport; the exact lower-level exception remains unavailable because the local/configuration exception branch still uses the sanitized generic detail.
- Fresh Facebook Reel destination: `599aea32-facd-4c18-9e91-11bd94e6c494`.
- Facebook Reel result: **PASS**. Automatic scheduler discovery/claim and independent Reel worker completed the lifecycle. Job `published`, destination/post/group `published/completed`, provider Reel ID `1651151029666388`, permalink `https://www.facebook.com/reel/1651151029666388/`, published at `2026-12-29 09:18:23 UTC`, lease released, and attempt count remained 1. No duplicate submission was observed.
- All temporary controlled worker containers were stopped; production publishing workers remain disabled. No quarantined destination was retried and no migrations were executed.

## Facebook Video swallowed preflight root cause — 2026-12-29

- The generic detail occurs only at `facebook_video_submission.py:412`, wrapping delivery URL creation, capability construction/asset resolution, Page credential resolution, and Graph API version lookup.
- Direct read-only runtime checks identified the confirmed underlying exception: `FacebookVideoDeliveryConfigurationError: Facebook video media delivery is not configured.` at `facebook_video_delivery.py:158`, raised by `_signing_secret()`.
- The production runtime has no valid `FACEBOOK_VIDEO_MEDIA_SIGNING_SECRET` configuration (the secret value was not printed). `PUBLIC_MEDIA_BASE_URL` and Graph API version resolve successfully.
- This is a deterministic local configuration failure before `_submit_request()` and explains why isolated lifecycle tests passed: their isolated runtime supplied the required media-delivery signing configuration.
- No production source, secret, database row, worker, or quarantined destination was changed. The exact production remedy is configuration-only: provide the existing approved media-delivery signing secret through the protected runtime configuration, then restart/deploy under explicit approval. Do not generate or print a token in logs.
- Reel remains accepted and frozen; it does not use this Video delivery/signing path.

## Facebook Video media-signing configuration preparation — 2026-12-29

- `facebook_video_delivery._signing_secret()` requires a UTF-8 secret of at least 32 bytes and rejects reuse of `BACKEND_SESSION_SIGNING_KEY`.
- `docker-compose.yml` passes `.env.docker` to the backend through `env_file`; no separate Compose mapping is required.
- Protected `.env.docker` currently has no `FACEBOOK_VIDEO_MEDIA_SIGNING_SECRET`, and the running backend has no runtime value. No secret was printed or generated during this preparation.
- The post-marker deterministic-failure classification remains a separate safety-review item and is not being expanded in this configuration correction.
- Pending approval: securely generate/store one stable 48-byte random secret in protected `.env.docker`, recreate only the backend with `--no-deps --no-build`, then validate configuration and capability-token behavior without external publishing.

## Facebook Video signing-secret correction — 2026-12-29

- Generated and stored a stable cryptographically random Base64 secret in protected `.env.docker`; its UTF-8 length is 64 bytes and it differs from the session signing key. The value was never printed, logged, committed, or included in documentation.
- Recreated only the backend with `docker compose --env-file .env.docker up -d --no-deps --no-build backend`; approved image remained `sha256:ef8e9567421f357c485ac4dac5ce2194d552ba0ec98ff14c252fad54ce50bf22`, health is healthy, and all workers remain disabled.
- Runtime signing validation passed. Capability-token creation and valid decoding passed; invalid and expired tokens were rejected; delivery for the quarantined Video job was rejected without mutation.
- Read-only Meta reconciliation found Reel ID `1651151029666388` as `/reel/1651151029666388/` created `2026-12-29T09:18:23Z`. No separate 29 December Facebook Video Feed publication was found. Other returned Page video objects predate the test and do not match the controlled Video attempt.
- Facebook Reel remains complete and frozen. The quarantined Video destinations were not retried. The environment is ready for one fresh controlled Facebook Video test, but explicit live-publishing approval is still required.

## Final controlled Facebook Video publication — 2026-12-29

- Eligibility was refreshed automatically and valid through `2026-12-29 09:59:09 UTC` before execution.
- Signing configuration passed at runtime with 64 UTF-8 bytes; validated media asset `d0a0286f-d6d8-411a-aae7-bc26e77a7e8d` was used.
- Exactly one fresh destination was created: `80b22104-217d-4255-b1a5-31b60e25b015`, with a unique idempotency key and identifiable caption.
- Facebook Video lifecycle: **PASS**. Automatic scheduler claim, submission, polling, and provider verification completed.
- Provider Video ID: `2062600561084323`.
- Provider permalink: `https://www.facebook.com/reel/2062600561084323/`.
- Destination/post/group: `published` / `published` / completed.
- Job: `published`, phase `complete`; external request marker and Meta verification timestamp persisted.
- Lease released; attempt count remained `1`; exactly one destination exists for the post, confirming duplicate prevention.
- Temporary controlled scheduler stopped and all production publishing workers remain disabled. No quarantined destination was retried.

## Story live verification inventory — 2026-12-29

- Facebook Video Feed live verification is accepted and frozen: provider ID `2062600561084323`.
- Facebook Reel live verification is accepted and frozen: provider ID `1651151029666388`.
- Facebook Image Story: **SKIPPED** because accepted production automatic-scheduler evidence already exists. Published destinations include `bc752911-d479-4a1c-bbcd-e2c9840607e7` and `fd6d93b8-b16b-46db-a125-5502abb2ccf2`, with confirmed provider-post evidence and completed groups.
- Facebook Video Story with original audio: **SKIPPED** because accepted production automatic-scheduler evidence already exists. Published destinations include `a82a2996-1882-4253-af50-f7fd2adf73bb`, `f5bafc36-374c-4075-8776-ddc67737a8e2`, and `ea9fd266-c316-454a-9707-3f9fed5eaea0`; the Facebook rows show confirmed provider-post IDs and completed groups.
- Instagram Image Story: **SKIPPED** because accepted production automatic-scheduler evidence exists at destination `a5f9e7a6-b84e-4427-adb1-da635f81a112`, with provider media ID `18003764814049271`, expiry, and completed group.
- Instagram Video Story with original audio: **SKIPPED** because accepted production automatic-scheduler evidence exists at destination `ea12ba06-709d-4e23-b8c6-101336d55d6e`, with provider media ID `18084868286746305`, expiry, and completed group.
- No Story workers were enabled, no duplicate Stories were created, and no quarantined Story destination was retried.

## Facebook text-only publishing verification — 2026-12-29

- **Status: SKIPPED / UNSUPPORTED by the current contract.** Read-only production evidence found no Facebook feed destination backed by a null media asset.
- `schma.py:27-63` requires `media_asset_id`, `media_url`, or `image_url` for `PostCreate`; `PublishingRequest.media_asset_id` is mandatory at `schma.py:108`.
- `publishing.py:213-244` creates publishing groups with `media_asset_id` and attaches destinations using the media binding. `models.py:765` defines `PublishingGroup.media_asset_id` as non-null.
- `models.py:966-1000` restricts publishing destinations to `image`, `video`, or `reel` media types and requires the composite media/post binding. The scheduler also resolves a tenant-owned `MediaAsset` before submission (`publishing_scheduler.py:316-326`).
- Therefore no live Facebook text-only post was created; no source change was made and no worker was enabled. A fresh publication would violate the existing API/database contract rather than verify supported functionality.
- Instagram text-only publishing is likewise unsupported: the same request requires a managed media asset, and `PostCreate` requires media before platform-specific validation. No Instagram text-only feature was introduced.
- Accepted Facebook and Instagram formats, including all four Story formats, remain frozen and unchanged.

## Facebook text-only implementation — 2026-12-29

- Implemented the additive request/model/provider/scheduler path locally. Facebook `media_type="text"` is restricted to `content_intent="feed"`, requires a non-empty caption, a Page target, and no media asset. Existing media formats remain media-backed.
- Added `facebook_publishing.publish_page_text()` using the Page `/feed` endpoint and existing owner-specific credential/permalink handling.
- Added scheduler text dispatch with provider ID/permalink persistence, history completion, lease release, and conservative reconciliation on submission/permalink failure.
- Added `migrations/postgres/036_add_facebook_text_publishing.sql` for nullable group/destination media bindings and text-scope checks.
- Focused tests and disposable PostgreSQL migration execution are **not complete**: the Python test runner and isolated PostgreSQL container were unavailable in this execution environment. No test count or migration-application result is claimed.
- Production readiness: **NOT READY**. Run focused tests and apply migration 036 only to a disposable restored database before any production approval. No production database, worker, live post, deployment, or migration was touched.

### Follow-up validation — 2026-12-29

- Docker Desktop is available; `pg-integration-20261228c` is running and PostgreSQL is accepting connections. The project `.venv` has pytest 9.2.0.
- A separate disposable database `text_publishing_validation_20261229` was created and restored from `backups/production-release-prep-20261229-video-diagnostics.dump`. Migration 036 applied successfully in one transaction. The restore contained 21 posts and 21 publishing groups; all had non-null media bindings before migration and remained valid after migration. The new text-scope and Facebook target constraints were inspected successfully.
- Focused Facebook text schema/provider tests: **6 passed** (`tests/test_facebook_text_publishing.py`). These cover Facebook-only text validation, empty caption rejection, Instagram/text rejection, text Story rejection, media asset requirement, and mocked `/PAGE_ID/feed` submission.
- The full automatic PostgreSQL scheduler lifecycle, tenant-isolation database test, idempotency integration test, and uncertain-outcome integration test remain pending; no production readiness claim is made until those focused tests run against `isolated_worker_test`.
- Frontend handover: [FACEBOOK_TEXT_FRONTEND_HANDOVER.md](D:\Backend\FACEBOOK_TEXT_FRONTEND_HANDOVER.md).
- Additional focused regression result: **19 passed, 6 subtests passed** (`tests/test_facebook_text_publishing.py` plus `tests/test_publishing_groups.py`).
- The existing scheduler PostgreSQL runner was invoked once with the disposable restored database but correctly refused it before tests: its safety contract requires the fixed database/role `test_instagram011_publish` and restricted credentials, not the restored validation database. Result: **0/8 executed; blocked by runner preflight**, with no production access and no test data mutation claimed. This is the remaining test-environment wiring blocker, not an application failure.

## Facebook text-only implementation-readiness assessment — 2026-12-29

The original requirement is not currently implemented. This is a functional gap, not an accepted unsupported feature. No source, production database, or deployment was changed during this assessment.

### Minimum backward-compatible design

- Add a Facebook-only `text` feed mode. Keep `PostCreate.media_type` media-only for existing image/video/reel requests, and add a dedicated text-only publishing request variant or an optional `media_asset_id` permitted only when `platform=facebook`, `content_intent=feed`, and `media_type=text`.
- Reject Instagram text-only requests at schema validation and again in the service boundary with a stable 422 error such as `Instagram text-only publishing is not supported.`
- Add `facebook_publishing.publish_page_text(access_token, page_id, message, graph_api_version)` using the existing owner-bound Page token and `/PAGE_ID/feed` POST path with `message`. Reuse existing response sanitization and permalink lookup.
- Extend the scheduler’s feed dispatch with a text branch before media lookup. It must resolve the owner/Page credential, verify the destination/post binding, submit exactly once, persist the provider Post ID and permalink, and use the existing `_finish`, history, lease, and idempotency machinery.
- Preserve mandatory managed-media validation for image/video/reel/Story/Reel paths; only the Facebook text branch may have a null asset.

### Files requiring changes after approval

- `schma.py`: additive Facebook text request validation and explicit Instagram rejection.
- `models.py`: allow the null media binding only for `facebook/feed/text`; update group/destination constraints and nullable media columns while preserving owner and target constraints.
- `publishing.py`: create/attach/edit support for the text branch and request hashing/idempotency.
- `publishing_scheduler.py`: owner credential resolution, text submission dispatch, provider-result persistence, and existing completion/duplicate fencing.
- `facebook_publishing.py`: `publish_page_text` provider adapter; reuse `get_facebook_permalink`.
- `main.py`: if the public `/posts/create` route remains supported for scheduling, add the text request path and retain all current media validation. The existing `/publishing/create`, edit, cancel, and retry routes should expose the additive text payload through their existing authentication and rate-limit dependencies.
- `tests/`: focused PostgreSQL/API tests for text creation, immediate/scheduled discovery, mocked `/feed` submission, provider ID/permalink, history, idempotency, tenant isolation, and Instagram rejection.
- `.openapi-deployed.json` and `FRONTEND_COMPLETE_INTEGRATION_GUIDE.md` (or the relevant frontend handover): regenerate/update the deployed-contract documentation only after the API schema is finalized.

### Proposed migration

Prepare a new numbered migration (next available migration, tentatively `036_add_facebook_text_publishing.sql`) rather than altering prior migrations. It should transactionally:

1. make `publishing_groups.media_asset_id` nullable;
2. make `publishing_destinations.media_asset_id` nullable;
3. replace the group/destination composite foreign keys with constraints that preserve owner/group identity and permit the null asset only for `facebook/feed/text`;
4. extend the post/group/destination media-type checks to allow `text` only for Facebook feed rows;
5. retain all existing owner, Page-target, status, lease, idempotency, and uniqueness protections; and
6. add a check preventing Instagram text rows and preventing text Stories/Reels.

The exact SQL must be generated and tested against the disposable PostgreSQL schema before approval. Existing rows must be validated before applying it; no production migration is authorized by this assessment.

### Frontend payload contract

Proposed existing-route payload for `POST /publishing/create`:

```json
{
  "caption": "Short Facebook text test",
  "media_type": "text",
  "content_intent": "feed",
  "facebook_page_id": "1476639612199659",
  "scheduled_at": "2026-12-30T10:00:00Z"
}
```

The existing `Idempotency-Key` header remains mandatory. `media_asset_id`, `media_url`, and `image_url` are omitted. Authentication, CSRF, tenant ownership, Page credential binding, and CORS remain unchanged. The response should use the existing publishing-group/destination representation and later expose `facebook_post_id`, permalink, status, and history through the existing read endpoint.

### Risks and estimate

## Lead Capture and Monitor Social Media review — 2026-12-29

## Customer onboarding assessment — 2026-12-29

### Customer onboarding implementation — 2026-12-29

### Final isolated onboarding verification — 2026-12-29

### Remaining focused onboarding verification — 2026-12-29

### Final onboarding release-blocker assessment — 2026-12-29

- The 10 skipped tests are the ten methods in `tests/test_ai_quota_postgres.py`, skipped by the class guard `skipUnless(CAMPAIGN_POSTGRES_ADMIN_URL and CAMPAIGN_POSTGRES_TEST_ENABLED == '1', 'isolated PostgreSQL quota harness disabled')`. They are environment-gated PostgreSQL AI quota tests, not onboarding/business-profile tests.
- Direct onboarding relevance: none of the ten tests exercises website extraction, profile ownership, AI profile-context injection, or onboarding completion. Existing accepted quota evidence and the 16-pass AI compatibility matrix cover the release’s currently verified quota behavior; the skips remain unverified environment-dependent tests rather than onboarding-specific blockers.
- Onboarding source set for a clean candidate: `models.py`, `business_profile.py`, `onboarding_routes.py`, `ai_generation.py`, `main.py`, `migrations/postgres/037_add_business_profiles.sql`, onboarding/security-context tests, and `CUSTOMER_ONBOARDING_FRONTEND_HANDOVER.md`. Exclude all Facebook text-only changes and `migrations/postgres/036_add_facebook_text_publishing.sql`.
- No production image was built. The clean release should be staged from the approved source allowlist, with `.env*`, backups, tests, logs, Git metadata, and temporary artifacts excluded; verify the resulting image does not contain migration 036 or text-only files before deployment.
- Proposed production sequence for later approval only: create binary-safe `pg_dump -Fc` backup; verify with `pg_restore --list` and disposable restore; run only `psql -v ON_ERROR_STOP=1 -f migrations/postgres/037_add_business_profiles.sql` against production; tag/preserve current backend rollback image; deploy backend with `docker compose --env-file .env.docker up -d --no-deps --no-build backend`; verify health/OpenAPI/auth/CORS, profile CRUD, tenant isolation, SSRF protections, and AI job context; rollback with the preserved explicit image tag if checks fail. No command was executed against production.

### Onboarding production release safety gate — 2026-12-29

### Clean onboarding candidate preparation — 2026-12-29

### Approved production release attempt — 2026-12-29

### Onboarding deployment rollback — 2026-12-29

### Corrected onboarding candidate assembly — 2026-12-29

### Final onboarding deployment — 2026-12-29

### Public curl recheck — 2026-12-29

### Cross-origin session/CSRF verification — 2026-12-29

- CORS preflight from `http://localhost:5173` and `http://127.0.0.1:5173`: **PASS**, HTTP 200, matching allow-origin, credentials true, and `X-CSRF-Token` allowed.
- Unauthenticated local onboarding profile: **PASS**, HTTP 401.
- Session contract: Secure HttpOnly SameSite=Lax host-only session cookie; Secure readable SameSite=Lax host-only `__Host-backend_csrf` cookie; state-changing requests require matching `X-CSRF-Token`. Frontend must use `credentials: "include"`.
- Preflight from the ngrok origin returned HTTP 400 because that origin is not in the configured CORS allowlist. If the frontend is hosted on ngrok, this is a genuine integration blocker requiring an approved origin configuration; no source change was made.

- `curl.exe` with `ngrok-skip-browser-warning: true` failed with error 7 for all public requests. DNS resolves to ngrok IPv6 addresses, while the execution environment could not establish TCP/TLS connectivity. Given local inspector evidence of recent HTTP 200 traffic, this is classified as an execution-environment network-path limitation, not a confirmed tunnel outage.
- Public 401, route presence, and CORS could not be independently verified in this environment. Local deployment evidence remains the source of truth until a network path with ngrok access is available.
- `/auth/csrf` is not part of the deployed contract. The actual CSRF flow uses the session-issued `__Host-backend_csrf` cookie and `X-CSRF-Token` header for state-changing requests. The frontend request is unsupported; no endpoint was added.

### Public ngrok connectivity recheck — 2026-12-29

- Public ngrok checks: **BLOCKED/UNAVAILABLE**. `/health`, `/openapi.json`, `/docs`, `/customer/onboarding/profile`, OpenAPI route parsing, and CORS preflight did not receive a response from `https://dandruff-fervor-crunchy.ngrok-free.dev`.
- No public 401 or route-availability claim is made. Local deployment remains healthy from the previous verification; this is a tunnel/frontend connectivity blocker only. No source, container, database, migration, or worker changes were made.

- Corrected candidate deployed with running image `sha256:4380a6bb76b90133e009cc647b1900639545b4c7eff26ce5bcf131589314768`.
- Migration 037 was not repeated. `business_profiles` exists; runtime grants are SELECT/INSERT/UPDATE only; migration 036 remains `NOT_APPLIED`.
- Local backend, Swagger, OpenAPI, onboarding route presence, and unauthenticated profile rejection passed. Existing counts remain 1 user, 24 posts, 12 media assets, 24 destinations. No publishing worker process is running and execution flags are disabled.
- Public ngrok health/OpenAPI initially returned 200, but subsequent public onboarding authentication probing was inconsistent and the tunnel became unavailable. Public onboarding authentication remains **UNCONFIRMED** and is a frontend connectivity blocker.
- No synthetic profile, paid AI call, live publishing, or GitHub push occurred.

- Exact defect corrected in the isolated staging workspace: `BusinessProfile` is now a top-level model after the complete `UserIdentity` definition; all original UserIdentity columns and constraints are restored.
- Corrected candidate: `backend-backend:release-candidate-20261229-onboarding-fixed`, image ID `sha256:4380a6bb76b90133e0098cc647b1900639545b4c7eff26ce5bcf131589314768`.
- Built-image validation passed: `models` and `main` imported with dummy isolated configuration; SQLAlchemy mappers configured; UserIdentity columns are `id,user_id,provider,authority,subject,created_at`; BusinessProfile columns and three expected constraints are present.
- Isolated candidate container started successfully against disposable `onboarding_prod_restore_20261229` with all workers disabled. OpenAPI returned 200 (77,096 bytes); onboarding profile returned 401 unauthenticated; all three onboarding routes were present. Disposable counts remained 1 user, 24 posts, 12 media assets.
- Image inspection confirmed migration 036 and Facebook text-only source are absent; no secrets, dumps, logs, or test artifacts were found.
- Isolated container was removed. Production remains on rollback image `sha256:ef8e9567421f357c485ac4dac5ce2194d552ba0ec98ff14c252fad54ce50bf22`; no deployment or database change occurred in this correction.
- Candidate is **READY FOR A NEW PRODUCTION DEPLOYMENT APPROVAL**. Migration 037 is already applied and must not be repeated.

- Migration 037 had succeeded before deployment and remains applied; it was not rolled back because the additive schema is compatible with the preserved rollback image. Migration 036 remains unapplied.
- The onboarding candidate failed startup with `sqlalchemy.exc.ConstraintColumnNotFoundError`: `UserIdentity`'s unique constraint could not find `provider`, caused by an incorrect clean-workspace insertion location for `BusinessProfile` in `models.py`.
- Rollback completed using `backend-backend:rollback-20261229-onboarding`, image ID `sha256:ef8e9567421f357c485ac4dac5ce2194d552ba0ec98ff14c252fad54ce50bf22`. Backend is healthy and local OpenAPI returns 200. Database and media services were not recreated and existing counts remain preserved.
- The candidate-only assembly defect is isolated and has been corrected in the staging workspace, but the approved candidate image was not rebuilt or redeployed. Production onboarding readiness is **BLOCKED** pending a new approved candidate build/review; no further production mutation should occur without approval.

- Candidate identity verified: `backend-backend:release-candidate-20261229-onboarding`, `sha256:7dd530e7747dcb4741c4b22dc7d9ad9ba0803a3ed2b86beb9bb969e067dd471e`.
- Fresh binary-safe backup created at `backups/production-release-prep-20261229-onboarding.dump` (363,784 bytes). `pg_restore --list` succeeded with 277 TOC entries; restore into disposable `onboarding_prod_restore_20261229` succeeded. Preserved counts in the restore: 1 user, 24 posts, 12 media assets.
- Current backend image preserved as `backend-backend:rollback-20261229-onboarding`, ID `sha256:ef8e9567421f357c485ac4dac5ce2194d552ba0ec98ff14c252fad54ce50bf22`.
- Migration 037 execution **blocked and rolled back transactionally**: production role `socialmedia_runtime` lacks `CREATE` privilege on schema `public`. Exact error: `permission denied for schema public` at `CREATE TABLE public.business_profiles`. `business_profiles` remains absent; existing counts remain 1 user, 24 posts, 12 media assets.
- Backend deployment was not attempted after the migration safety failure. Current backend remains healthy on the prior image. No production data, volumes, credentials, workers, or publishing state were modified.
- Final production readiness: **BLOCKED** pending explicit resolution of the migration-role privilege (or approved DBA execution using the existing migration), followed by the already prepared backend-only deployment and verification. Do not grant privileges or rerun migration until approved.

- Clean workspace: `.release-staging-onboarding-20261229` (separate from the working tree). Baseline source was the preserved currently deployed candidate lineage, image `sha256:ef8e9567421f357c485ac4dac5ce2194d552ba0ec98ff14c252fad54ce50bf22`, with only onboarding files, migration 037, and isolated shared-file onboarding additions integrated.
- Candidate: `backend-backend:release-candidate-20261229-onboarding`, image ID `sha256:7dd530e7747dcb4741c4b22dc7d9ad9ba0803a3ed2b86beb9bb969e067dd471e`.
- Image inspection: migration 037 and onboarding routes are present; migration 036 and Facebook text-only source markers are absent; no `.env`, dump, log, or backup artifacts were found in the inspected image paths.
- Current production process state: only Uvicorn is running in `backend-backend-1`; no scheduler or publishing worker process is running. `INSTAGRAM_STORY_PUBLISHING_ENABLED=1` is a capability flag in the current environment; it does not start a worker by itself. The proposed onboarding override sets it to `0` along with all scheduler/video/reel/worker flags, without altering credentials or secrets.
- Proposed disabled-worker overlay is staged at `.release-staging-onboarding-20261229/docker-compose.onboarding-release.override.yml`; it has not been applied.
- Clean candidate build and image inspection passed. Production backup, migration 037, deployment, and container recreation remain unexecuted pending the separate production mutation step. The earlier configuration blocker is resolved in the proposed deployment configuration; clean release isolation is resolved for the candidate.

- **BLOCKED before production mutation.** The working tree contains broad unrelated/unapproved modifications and preserved artifacts; a clean onboarding-only release candidate image has not been built or proven to exclude Facebook text-only changes and migration 036.
- The current `.env.docker` contains `INSTAGRAM_STORY_PUBLISHING_ENABLED=1`, conflicting with the required all-publishing-workers-disabled precondition. No worker configuration was changed.
- No production backup, migration, deployment, or container recreation was attempted after this failed safety check. Existing backend image remains unchanged and production data/media remain untouched.
- Final readiness: **READY FOR PRODUCTION APPROVAL REQUEST** for onboarding only, conditional on the clean candidate build/review and the explicit migration/deployment approval boundary. The ten quota skips remain documented as environment-dependent non-onboarding verification items.

- Directly affected AI compatibility matrix: **16 passed, 10 environment-gated skips** across generation, video, reel/story, caption/hashtag, and quota tests. No paid providers were called.
- Website security/context tests after the transport correction: **8 passed**. The confirmed DNS transport defect was fixed: preview now connects to the validated public IP while sending the original hostname for HTTPS certificate/SNI validation; redirects are revalidated, capped at four, and responses are bounded to 512 KiB with an 8-second timeout and HTML content-type restriction.
- Existing quota/idempotency evidence remains preserved; the focused matrix introduced no quota regression. Production readiness remains **NOT READY** because the 10 environment-gated AI/PostgreSQL tests remain unverified and migration 037 has not been applied to production.

- Website security/context tests: **8 passed**. Covered private/loopback/link-local rejection, DNS re-resolution/rebinding detection, unsupported content handling, untrusted text as data, and two-tenant profile context separation.
- A DNS rebinding gap was found and minimally corrected: website preview now revalidates DNS immediately before every request and after redirect resolution. The correction is in `business_profile.py`; no other modules were changed for security.
- Two synthetic tenants received distinct AI business contexts; profile values remained owner-specific. Existing AI job creation remained queued and did not publish or schedule content. Provider calls were not made.
- The requested full caption/image/video/reel/Story quota matrix was not rerun; existing accepted AI/quota evidence remains preserved. New onboarding context tests cover text job context only. Production readiness remains **NOT READY** until the complete directly affected AI-generation matrix is executed.

- Migration 037 was applied successfully to fresh disposable database `onboarding_validation_20261229` restored from `production-release-prep-20261229-video-diagnostics.dump`. Existing schema data remained valid: 1 user, 0 profiles before test insertion. The profile table has owner FK, unique owner constraint, onboarding-method/completion checks, timestamps, and required company name.
- Existing focused onboarding tests remain **3 passed**. No unrelated accepted tests were repeated.
- The requested broader website security, two-tenant AI-context, quota, and all media-generation regression matrix has not been fully executed. Current implementation has basic HTTPS/public-IP/redirect/content-size/content-type protections, but DNS rebinding resistance and full redirect/download/timeout coverage require additional focused tests before production readiness.
- Frontend handover created: [CUSTOMER_ONBOARDING_FRONTEND_HANDOVER.md](D:\Backend\CUSTOMER_ONBOARDING_FRONTEND_HANDOVER.md).
- Clean onboarding-only release scope: `models.py`, `business_profile.py`, `onboarding_routes.py`, `ai_generation.py`, `main.py`, `migrations/postgres/037_add_business_profiles.sql`, onboarding tests, and the handover document. Explicitly exclude Facebook text-only changes and migration 036.
- Production readiness: **NOT READY** pending the broader security and AI-context verification matrix. No production migration, deployment, paid AI call, worker enablement, publishing, or GitHub push occurred.

- Implemented owner-scoped `BusinessProfile`, transactional migration `037_add_business_profiles.sql`, manual profile GET/PUT, website preview/confirmation endpoints, and AI generation profile context parameters.
- Website preview enforces HTTPS, DNS resolution, public/global IPs, redirect revalidation, content-type filtering, bounded response reads, timeout, and editable/null uncertain fields. Website text is treated as data only; preview does not persist or publish.
- Focused onboarding tests: **3 passed** (`tests/test_customer_onboarding.py`): manual round trip, non-persisted website preview, and private-address rejection.
- Production migration validation and full AI-provider-context regression are pending. No production migration, deployment, paid AI call, worker enablement, publishing, or GitHub push occurred.
- Production readiness: **NOT READY** until migration 037 is validated against a disposable restore and the AI context/SSRF regression checks are expanded and passed.

- No customer business-profile model, onboarding routes, website extraction service, manual onboarding contract, logo/brand profile persistence, or onboarding migration was found. Customer onboarding is **missing functionality**, not partially implemented.
- Existing `users`/identity models provide tenant identity only. Existing AI routes accept free-form prompts and text-generation options; they do not load a customer business profile into generation context. AI quota/idempotency/ownership infrastructure can be reused.
- Minimum implementation: add an owner-scoped `business_profiles` table/model and migration; `GET/POST or PUT /customer/business-profile` plus `POST /customer/business-profile/website/preview`; require explicit confirmation before persistence; support manual and reviewed website-extracted fields through one profile model.
- Profile fields should include company name, industry, description, products/services, website, location/contact, logo reference, brand colors, audience, tone, language, and social goals. Uncertain extraction fields remain null/editable and are never fabricated.
- Website retrieval requires a bounded HTTPS-only fetcher with DNS/IP private-network rejection, redirect revalidation, response-size/time/page-count limits, content-type checks, no credentials/cookies, and extraction isolation. Retrieved text is untrusted and must be delimited/ignored as instructions before AI context use.
- AI integration should add a server-side profile-context builder to existing generation job parameters/prompts, preserving customer-controlled generation, scheduling, publishing, quota, tenant isolation, and no automatic publishing.
- Focused tests required: manual CRUD/validation, website preview SSRF/redirect/download limits, confirmation/edit flow, tenant isolation, profile-to-AI context, missing-field behavior, logo/media ownership, and no auto-publish. Estimated implementation: **6–10 active hours**, plus migration/disposable PostgreSQL validation and frontend verification.
- No onboarding source or production data was modified.

### Deployed API readiness and Dashboard review

- Local backend OpenAPI: **PASS**, `http://127.0.0.1:8001/openapi.json` returned 200 and 73,832 bytes. The exact Lead routes (`/leads`, `/leads/summary`, `/leads/export.csv`, `/leads/{lead_id}`, `/leads/{lead_id}/notes`) and Monitoring routes (`/monitoring/accounts`, `/monitoring/posts`, `/monitoring/summary`, `/monitoring/posts/{destination_id}`) are present.
- Protected endpoint checks: `/leads`, `/monitoring/summary`, and `/analytics/summary` each returned 401 without authentication. CORS is configured for `http://localhost:5173` and `http://127.0.0.1:5173`, with credentials and the existing authorization/CSRF/idempotency headers.
- Ngrok checks: **unavailable** for both `/health` and `/openapi.json` (connection failure). The local `/health` route returned 404, while OpenAPI was available; no source or deployment change was made.
- Lead and Monitoring handovers match the deployed local OpenAPI route inventory. Public tunnel availability remains a deployment/runtime issue to recheck.
- Dashboard: **implemented and focused-test evidence exists** in `tests/test_analytics_dashboard.py` (four test methods, not rerun). Routes are `GET /analytics/summary` and `GET /analytics/trends`; the existing handover documents owner-scoped read-only operation and explicit unavailable status for unverified provider engagement/ROI metrics. Local OpenAPI route availability was not separately queried because the route inventory is already present in the deployed document; authentication behavior was confirmed with a 401.

- Lead Capture: **implemented and verified** for owner-scoped operational lead management. Routes are in `lead_routes.py`, services in `leads.py`, models in `models.py`, and schema migration 025 exists. Focused tests: **4 passed** in `tests/test_lead_management.py`.
- Lead Capture supports manual CRUD, listing/filtering/pagination, summary, CSV export, notes, status history, campaign ownership validation, duplicate email protection, and tenant isolation. Facebook/Instagram Lead Ads webhooks and provider ingestion are **missing**, not partially verified.
- Monitor Social Media: **implemented and verified** for owner-scoped operational monitoring. Routes are in `social_monitoring_routes.py`, service in `social_monitoring.py`. Focused tests: **4 passed** in `tests/test_social_monitoring.py`.
- Monitoring supports connected-account health, stored publishing destination/post listing, date/platform/account/campaign/status filters, pagination, summaries, and tenant isolation. Provider engagement metrics and Meta synchronization are explicitly **unimplemented**; likes/comments/shares/reach/impressions return unavailable rather than fabricated values.
- Existing frontend integration documents were reviewed and separate handovers were prepared: [LEAD_CAPTURE_FRONTEND_HANDOVER.md](D:\Backend\LEAD_CAPTURE_FRONTEND_HANDOVER.md) and [MONITOR_SOCIAL_MEDIA_FRONTEND_HANDOVER.md](D:\Backend\MONITOR_SOCIAL_MEDIA_FRONTEND_HANDOVER.md).
- Deployed ngrok OpenAPI/health requests were unavailable during this review, so deployed availability remains **pending confirmation**. No source code, database, deployment, migration, worker, or production data was changed.

### Scheduler bootstrap diagnostic — 2026-12-29

- Temporary runner diagnostics captured the exact failure without credentials or SQL parameters: `ProgrammingError`, SQLSTATE `42P01`, primary message `relation test_instagram011_publish_<random>.publishing_groups does not exist`.
- The failure occurs in `SchedulerPostgresTests.create_tables()` at `tests/test_publishing_scheduler_postgres.py:73`, during the historical migration/schema bootstrap. It is not an application test failure and no scheduler test executed.
- Result remains **0/8**. No fabricated table, migration history, production object, or test result was created. Production readiness remains **NOT READY**.

### Scheduler runner environment resolution — 2026-12-29

- Provisioned the exact restricted database `instagram_migration011_test` and role `instagram_test_runner` inside `pg-integration-20261228c`; disposable host port is 55432 and production containers were untouched.
- Added only a test-only `DISPOSABLE_PG_TEST_PORT` setting while retaining exact database, role, loopback, and privilege checks.
- The runner still stops at its existing privilege preflight (`test_instagram_publishing_postgres.py:67`) before executing tests. Result remains **0/8 executed**; one further read-only inspection of the returned privilege tuple is required. No scheduler test result or production-readiness claim is made.
- Read-only privilege inspection completed: expected restricted fields passed after correction. The corrected tuple has database `instagram_migration011_test`, role/session `instagram_test_runner`, CONNECT/CREATE/TEMP true, CONNECT to sentinel `Social media` false, no elevated role attributes, and no privileged memberships.
- The runner then advanced beyond privilege preflight but stopped during disposable schema setup at `test_publishing_scheduler_postgres.py:73` with SQLSTATE `42P01` (undefined relation). Result remains **0/8 executed**. This is now a schema-bootstrap prerequisite issue, not a privilege issue; no production data was accessed.
- A narrowly scoped bootstrap correction was attempted using migration 013's authoritative `publishing_groups` DDL before dependent statements. The runner still reports `test_publishing_scheduler_postgres.py:76`, SQLSTATE `42P01`, missing the disposable schema's `publishing_groups` relation. The correction was not accepted as successful and no test result was fabricated. Scheduler execution remains **0/8**; Text Post implementation and prior validation remain preserved.

Primary risks are composite foreign-key/check-constraint compatibility, stale media-only assumptions in serializers and scheduler preflight, and ensuring no external retry after an uncertain `/feed` response. These are contained by an additive `text` branch and focused disposable PostgreSQL tests. Estimated implementation and focused verification: **4–6 active hours**, excluding production approval, migration backup, deployment, and live verification. No live Facebook post should be created until those checks pass and explicit approval is obtained.

### Automatic Meta Lead Capture assessment — 2026-12-29

- Existing reusable functionality: owner-scoped Lead, LeadNote, and LeadStatusHistory models; manual CRUD/listing/filtering/pagination; summaries and CSV export; notes/status history; campaign ownership checks; normalized per-owner duplicate-email protection; and the existing 4 focused Lead Capture tests. Ownership comes from the authenticated internal user, not a client owner identifier.
- Existing Facebook integration reusable for ownership: encrypted Facebook Page/User credentials, owner/Page binding, active credential resolution, and Page connection/eligibility flows. Publishing authorization is not proof of Lead Ads authorization.
- Confirmed missing functionality: no Meta leadgen webhook route, verification challenge handler, X-Hub-Signature-256 validator, durable webhook-event inbox/queue, Graph lead retrieval, Page subscription management, Lead Access check, automatic mapping into Lead, or durable Meta lead/form/ad identifier storage/idempotency key.
- Proposed minimum implementation: next independent transactional migration (proposed 038_add_meta_lead_ingestion.sql) for a durable event/idempotency table and nullable Meta identifiers associated with the existing Lead; a Page-object GET/POST webhook; raw-body HMAC-SHA256 verification; durable event persistence before acknowledgement; and a controlled processor that resolves Page ID to the owner-bound credential, retrieves from Graph, validates ownership, and inserts exactly once. Preserve the existing internal campaign_id.
- Safety: acknowledge after durable persistence; bounded retries and terminal review/dead-letter state; unique platform/Page/Meta lead ID constraints and row locking; PII/token redaction; minimum retention; no ownership inferred from payload-supplied customer IDs.
- Facebook and Instagram Lead Ads should use the Page leadgen workflow when Meta delivers the notification to the connected Page; Instagram still requires the applicable Instagram/Page association and Meta configuration. Verify Page ID and owner binding for every event.
- External prerequisites: HTTPS callback and verify token; Meta App Secret; Page leadgen subscription and app installation; current lead-retrieval permissions and Lead Access authorization. Existing publishing permissions/tokens do not prove leads_retrieval or Lead Access. App Review/Business Verification may be required, plus an operator-provided test Page/form or Meta test lead.

### Automatic Meta Lead Capture focused validation — 2026-12-29

- Migration 038 was validated in isolated database `meta_lead_validation_20261229` inside `pg-integration-20261228c`, restored from `backups/production-release-prep-20261229-onboarding.dump`. Only migration 038 was executed. Existing counts remained unchanged: 1 user and 0 leads in the restore. The new event table, six Meta lead columns, unique provider indexes, status/attempt constraints, and existing Lead owner/campaign constraints were verified.
- Focused mocked ingestion tests: **7 passed**. Covered signature validation, durable event acceptance, duplicate delivery, mocked Graph retrieval and Lead insertion, provider metadata, same-email conflict behavior, unknown Page handling, bounded retry/dead-letter behavior, and disabled-by-default processor execution. No live Meta request occurred.
- A demonstrated defect was corrected: webhook duplicate handling could leave the SQLAlchemy session in a failed transaction after a uniqueness race; duplicate prechecking and rollback-safe retry finalization now preserve the event transaction. The processor remains an explicit opt-in entry point and is not started by application startup.
- Remaining verification gaps: full PostgreSQL concurrency testing, explicit Instagram payload coverage against a Meta test fixture, and production-like credential/permission failure tests remain to be run. Automatic processing remains disabled by default.
- Production readiness remains **NOT READY**. External blockers are Meta App Review/Business Verification as applicable, `leads_retrieval`/Lead Access authorization, Page `leadgen` subscription, operator configuration of secrets, migration approval, and explicit worker/deployment approval.

### Automatic Meta Lead Capture remaining technical checks — 2026-12-29

- New focused checks: **4 passed** (`tests/test_meta_lead_capture_remaining.py`). Verified active-lease exclusion and expired-lease recovery, Instagram-origin fixture mapping through a connected Page, preservation of unknown provider platform metadata, and disabled-by-default processor behavior.
- A demonstrated portability defect was corrected: SQLite test datetimes can be timezone-naive while PostgreSQL returns timezone-aware values; lease comparison now normalizes naive values to UTC before evaluating recovery.
- Explicit processor command: `META_LEAD_PROCESSOR_ENABLED=1 python scripts/process_meta_leads.py`. Without the flag it exits disabled; the API does not start it.
- The existing isolated PostgreSQL migration validation remains accepted. The new lease/Instagram checks ran against isolated test fixtures; no production data or Meta transport was used.
- Real PostgreSQL concurrency validation completed in `meta_lead_validation_20261229` using two independent SQLAlchemy sessions and restricted non-superuser `instagram_test_runner`: **1 new test passed**. Concurrent webhook delivery left exactly 1 durable event; concurrent processing produced exactly 1 successful claim and 1 `already_processed` result; final durable Lead count was exactly 1; no worker transaction remained failed. A result-classification issue was corrected so an already-completed event is not reported as a second successful claim. Automatic Meta Lead Capture is now **TECHNICALLY VALIDATED IN ISOLATION**, pending external Meta authorization and production release controls.

### Privacy Policy draft endpoint — 2026-12-29

- Added unauthenticated `GET /privacy-policy`, implemented in `privacy_policy.py`, returning a responsive HTML draft for Alche Social Publisher. It contains implementation-supported data practices and distinguishes deployed functionality from isolated-tested/pending Meta Lead Ads functionality.
- Focused endpoint tests: **2 passed**. Verified public HTTP 200 HTML response, draft notice, Meta Lead Ads disclosure, and absence of credentials, bearer tokens, or customer data.
- The policy intentionally contains operator-confirmation placeholders for legal entity/operator name, privacy contact, business address if required, effective date, retention periods, backup retention, deletion timing, provider commitments, and account/data deletion procedure.
- Proposed public URL after approval and stable hosting: `https://<company-approved-domain>/privacy-policy`. The current ngrok URL is temporary controlled-test infrastructure and must not be treated as the durable production policy URL.

### Live Social Media Engagement Metrics assessment — 2026-12-29

- Existing reusable functionality: owner-scoped Monitoring routes (`/monitoring/accounts`, `/monitoring/posts`, `/monitoring/summary`, `/monitoring/posts/{destination_id}`), Dashboard routes (`/analytics/summary`, `/analytics/trends`), publishing history, provider IDs/permalinks on `Post`, owner-bound encrypted Facebook Page and Instagram credentials, account expiry reporting, and explicit `unavailable` engagement responses. Existing tests and tenant ownership behavior remain accepted.
- Confirmed missing functionality: no metric snapshot model/table, provider Insights retrieval client, synchronization timestamp/state, metric worker, rate-limit/retry handling, or integration of actual engagement values into Monitoring/Dashboard. Current responses deliberately report provider metrics as unavailable rather than zero.
- Provider mapping: Facebook feed/image posts use the published Page post/photo node and Page/Post Insights; Facebook videos use Video Insights; Facebook Reels use the applicable Reels/Video Insights endpoint; Facebook Stories have limited/short-lived availability and must be treated as metric-specific/possibly unavailable rather than inferred. Instagram image/video/reel media use the Instagram media Insights endpoint, with metric availability varying by media type and account state; Instagram Stories are time-limited and metric-specific. Provider IDs are available for most accepted published records, but every sync must reject missing or ambiguous IDs.
- Supported metric categories require per-endpoint validation rather than a universal schema: reactions/likes, comments, shares, reach/impressions, media views/plays, and other provider-returned metrics where the configured Graph version permits them. Meta documents Page/Post Insights, Video/Reels Insights, and Instagram media Insights separately; unsupported, deprecated, permission-denied, expired, and unavailable values must remain explicit states. Meta currently documents deprecations for several Page metrics above Graph API v25, so the configured v27.0 calls must use the current metric catalog.
- Required permissions are not currently evidenced by the application: Facebook `read_insights` plus the connected Page user’s `ANALYZE` task/appropriate Page access; Instagram `instagram_manage_insights` (or the applicable current permission variant, including `instagram_business_manage_insights` where Meta requires it) and a connected Instagram Professional account. Existing publishing permissions such as `pages_read_engagement` do not prove Insights authorization. Advanced access/App Review and Business Verification may be required.
- Minimum implementation: additive metric snapshot table keyed by owner, destination/post/provider ID, platform, metric name, provider period, and captured timestamp; sync status/error/next-attempt fields; owner-bound provider clients; explicit metric availability/error states; bounded retries with rate-limit backoff; expired-credential handling; and configurable opt-in synchronization interval. Integrate snapshots into existing Monitoring/Dashboard responses without changing publishing records or historical operational counts.
- Security: resolve credentials only through the existing owner/account binding, never accept provider IDs or account IDs from a different tenant, avoid logging tokens or response PII, and reject cross-tenant/mismatched provider objects. Do not calculate ROI or advertising expenditure without verified Ads Insights data and explicit scope.
- Focused testing plan: mocked Facebook Page/Post/Photo/Video/Reel Insights and Instagram media responses; supported/unsupported/deprecated metrics; missing provider IDs; permission and expired-token errors; rate-limit and transient retry behavior; snapshot idempotency; interval scheduling; historical snapshots; two-tenant isolation; Dashboard/Monitoring response compatibility; and explicit unavailable states. No source, migration, Meta setting, worker, live request, or deployment was changed in this assessment.
- Official references: [Meta Insights overview](https://developers.facebook.com/docs/insights/overview), [Insights API references](https://developers.facebook.com/docs/insights/references/), [Facebook Page Insights](https://developers.facebook.com/docs/graph-api/reference/insights/), and [Facebook Post Insights](https://developers.facebook.com/docs/graph-api/reference/post/insights). Meta states that Insights access depends on permissions and Page `ANALYZE` capability, and documents separate endpoints for Instagram media, Reels, Videos, and Pages.
- Estimate: **12–20 active engineering hours** for the additive snapshot/sync implementation and focused mocked verification, excluding Meta App Review/Business Verification, operator permission refresh, and production rollout. Live engagement metrics: **NOT READY**; existing operational Monitoring/Dashboard functionality remains accepted.

### Live Engagement Metrics implementation — 2026-12-29

- Implemented locally: `engagement_metrics.py`, additive `EngagementMetricSnapshot` model, migration `039_add_engagement_metric_snapshots.sql`, additive Monitoring `metrics` response fields, `LIVE_ENGAGEMENT_METRICS_FRONTEND_HANDOVER.md`, and focused tests.
- Focused tests: **4 passed**. Covered content-specific metric sets, explicit unsupported/missing/available states, mocked Instagram Insights request mapping, and default-disabled synchronization.
- Migration 039 is additive and unapplied. Migrations 036 and 038 remain preserved. No live provider calls, production migrations, Meta settings, workers, deployments, or production data changes occurred.
- Final technical validation: **3 passed** in `tests/test_engagement_metrics_remaining_validation.py` against `engagement_metrics_validation_20261229` with independent PostgreSQL sessions. Concurrent lease claims yielded one claimant, duplicate logical snapshot uniqueness remained intact, and transactions completed without abandoned leases. Provider classification covered retryable rate limits, non-retryable permission failures, stale transient failures, bounded exponential backoff, and partial/unavailable metrics. Live Engagement Metrics is **TECHNICALLY VALIDATED IN ISOLATION**. Live production readiness remains **NOT READY** pending Meta authorization, Page `ANALYZE`, App Review/Business Verification where required, migration approval, and controlled worker rollout.

### Live Meta metrics evidence mapping — 2026-12-29

- Compared accepted v27.0 read-only evidence with `engagement_metrics.py`; corrected provider normalization for nested Facebook reaction/comment summaries, Facebook `post_media_view` lifetime views, omitted shares, Instagram `like_count`/`comments_count`, and genuine provider zeros. Added **3 focused tests passed**. No accepted tests or live Graph checks were repeated.
- Canonical Facebook Page Post ID handling uses the persisted provider ID; no alternate ID is inferred. Omitted provider fields remain unavailable, while returned zero values remain zero.
- Prepared additive OAuth scope changes: `facebook_oauth.py` adds `read_insights` to the existing Page connection scope; `instagram_oauth.py` adds `instagram_manage_insights` while retaining existing Instagram scopes. Existing credentials are untouched. Before deployment, the permission diagnostics response must explicitly expose and validate the new Facebook permission rather than relying on the requested scope alone.
- Exposed Graph Explorer testing tokens must be treated as compromised and invalidated by the operator. They were not copied into source, logs, or documentation. Replacement must use the existing OAuth flow and encrypted credential helpers after successful permission consent.
- Controlled rollout remains pending: owner reauthorization for Insights permissions, migration 039 approval, backup, owner-scoped read-only sync, Monitoring/Dashboard verification, and explicit worker activation. Remaining live content-type gaps are Facebook video/reel/story and Instagram video/reel/story Insights. Production readiness: **NOT READY**.

### Engagement metrics release preparation — 2026-12-29

- Clean release contents are limited to the verified Onboarding baseline plus the approved engagement metrics files: `engagement_metrics.py`, `models.py` snapshot model, `migrations/postgres/039_add_engagement_metric_snapshots.sql`, `analytics_dashboard.py`, `social_monitoring.py`, `scripts/sync_engagement_metrics.py`, OAuth scope changes, and the metrics handover/tests. Facebook text-only, Automatic Meta Lead Capture, and Privacy Policy draft changes are excluded from the release scope.
- Migration 039 depends on existing `users` and `publishing_destinations`; it is additive, transactional, and requires only narrowly scoped runtime table privileges. Backup, restore, migration, and rollback commands are prepared but not executed. Publishing and metrics workers remain disabled.
- Release blockers: permission diagnostics must verify the newly granted Insights scopes; operator must invalidate exposed Graph Explorer tokens and reauthorize the owner without replacing the old credential until the new token passes read-only validation; migration/deployment approval; and remaining content-type-specific live reads. No production mutation occurred.

### Engagement metrics permission diagnostics — 2026-12-29

- Added explicit Facebook `read_insights` diagnostics state (`granted`, `declined`, or `not_returned`) without changing publishing validation. Added Instagram Insights authorization-state evaluation for active, non-expired encrypted credentials with `instagram_manage_insights`; missing/expired/revoked states remain metrics-only and do not block publishing.
- Added replacement validation requiring owner binding, account identity, required Insights permission, and a successful read-only check before replacement. Existing credentials remain untouched on failure.
- New focused tests: **3 passed** (`tests/test_engagement_permission_diagnostics.py`). Accepted metrics tests and live Graph checks were not repeated.
- Engagement staging: `.release-staging-engagement-20261229`. Candidate tag `backend-backend:release-candidate-20261229-engagement-metrics`, image ID `sha256:a030118746eb4a1062b98515b7e0c8d36a9f54ba5c3a5d4bc4e5ee6b395ac2ab`. The image includes only the verified Onboarding baseline plus metric snapshots/migration 039, provider normalization, Monitoring/Dashboard integration, opt-in worker, OAuth/permission diagnostics, and handover documentation. Image inspection confirmed migrations 036/038, Meta Lead Capture files, and Privacy Policy endpoint files are absent.
- Candidate validation passed: model/main imports and SQLAlchemy mapper configuration; temporary isolated container startup; root HTTP 200; OpenAPI HTTP 200; Monitoring, Analytics, and Onboarding routes present; all publishing and metrics execution flags disabled. No deployment or production mutation occurred.
- Publishing and engagement workers remain disabled. Production readiness: **NOT READY** pending clean candidate assembly/startup validation, token invalidation and owner reauthorization, migration 039 approval, and controlled rollout approval.

### Engagement Metrics production safety gate — 2026-12-29

- Current production backend: `backend-backend-1`, image `backend-backend:release-candidate-20261229-onboarding-fixed`, ID `sha256:4380a6bb76b90133e0098cc647b1900639545b4c7eff26ce5bcf131589314768`. Database identity: `socialmedia_docker` / `socialmedia_runtime`, PostgreSQL 18.1.
- Fresh backup: `backups/production-engagement-safety-20261229-171713.dump`, 195,952 bytes. `pg_restore --list` succeeded; restore into disposable `production_engagement_restore_20261229` succeeded. Preserved counts in both production and restore: 1 user, 24 posts, 12 media assets.
- Rollback tag: `backend-backend:rollback-20261229-engagement-metrics`, ID `sha256:4380a6bb76b90133e0098cc647b1900639545b4c7eff26ce5bcf131589314768`.
- Migration 039 was inspected but not executed. It depends on existing `users` and `publishing_destinations`, is transactional, and creates only the additive snapshot table/index. Production currently has no `engagement_metric_snapshots` table. Runtime role has no schema CREATE privilege and has existing table SELECT access, preserving least privilege. Migrations 036 and 038 artifacts are absent (`text`/Meta Lead ingestion objects are not present).
- Worker flags remain disabled: scheduler, Facebook Video, Facebook Reel, Instagram Story, and Engagement Metrics synchronization are all disabled/blank in the running backend. No worker was enabled.
- Token procedure: in Meta App settings/operator token tools, invalidate only the exposed Graph Explorer test tokens by their individual token/session controls; do not revoke the app, Page, user authorization, or connected production credentials. Then reauthorize through the existing owner OAuth flow and validate the replacement before encrypted storage. Token invalidation is isolated to those test tokens and should not affect existing production authorization unless the same token was mistakenly reused, which must be checked first.
- Prepared commands after explicit approval: apply migration 039 with `psql --set=ON_ERROR_STOP=1 --single-transaction`; recreate only backend with the approved candidate and disabled-worker override; verify health/OpenAPI/auth/CORS, schema/count preservation, then perform owner reauthorization and one-time read-only synchronization. Rollback selects `backend-backend:rollback-20261229-engagement-metrics` explicitly and does not revert migration 039; the additive table must remain if snapshots exist.
- Safety gate status: **READY FOR EXPLICIT PRODUCTION MIGRATION/DEPLOYMENT APPROVAL**, not deployed. Remaining blockers are operator token invalidation, Insights reauthorization, and explicit approval at the production mutation boundary.

### Graph Explorer token provenance audit — 2026-12-29

- Read-only audit reviewed OAuth write paths and sanitized logs. Facebook and Instagram credentials are accepted through the application OAuth callback, encrypted before persistence, and stored owner/account-scoped; no Graph Explorer token source, token value, or provenance marker exists in the repository, logs, or credential metadata.
- Production metadata shows 1 active Facebook Page credential for Page `1476639612199659`, 1 Facebook user credential, and 1 active Instagram credential for account `17841461968837491`. Encrypted token values were not read, exported, compared, or logged. Instagram’s stored granted-permission list is empty; Facebook Page credentials do not persist a permission list. Therefore it cannot be established whether any exposed Explorer token was reused.
- Migration 039 and the verified backend deployment are technically independent of credential remediation while all workers remain disabled and credentials remain unchanged: migration 039 is additive, and startup does not perform Insights calls. Credential remediation must precede owner reauthorization or live synchronization, not the schema-only deployment boundary.
- Controlled rotation plan: (1) operator invalidates only the exposed Explorer token sessions; (2) do not revoke app-wide authorization or disconnect Page/Instagram accounts; (3) reauthorize each owner through existing OAuth with Insights scopes; (4) validate owner/account identity, permissions, expiry, and one read-only Insights call; (5) atomically store the replacement through existing encryption helpers only after validation; (6) retain the prior credential until successful replacement, then revoke it through the approved provider procedure. If validation fails, leave the existing credential unchanged and keep synchronization disabled.
- Minimum safe next action: operator confirms approval to proceed with migration/deployment independently while keeping credentials and workers unchanged, and separately schedules controlled credential rotation before any live metrics synchronization. Provenance remains **UNESTABLISHED**, not evidence of compromise or safety.

### Engagement Metrics production deployment — 2026-12-29

- Migration 039 applied transactionally using the authorized migration role with `ON_ERROR_STOP`/single-transaction semantics. The additive `engagement_metric_snapshots` table and index were created; only SELECT/INSERT/UPDATE/DELETE plus sequence usage were granted to `socialmedia_runtime`.
- Candidate deployed without rebuild: `backend-backend:release-candidate-20261229-engagement-metrics`, running image `sha256:a030118746eb4a1062b98515b7e0c8d36a9f54ba5c3a5d4bc4e5ee6b395ac2ab`.
- Post-deployment verification: root HTTP 200; OpenAPI HTTP 200; protected Leads, Monitoring, Analytics, and Onboarding endpoints returned 401 unauthenticated; CORS preflight returned 200 with configured origin and credentials; snapshot runtime privileges verified.
- Production preservation: 1 user, 24 posts, 12 media assets. Migration 036 and 038 objects remain absent. Existing encrypted credential rows and account associations were not modified.
- Effective flags: publishing scheduler, Facebook Video, Facebook Reel, Instagram Story, generic worker, and Engagement Metrics synchronization all disabled (`0`). No live Meta requests, publishing, or synchronization occurred.
- Credential provenance remains **UNESTABLISHED** and is not marked resolved. Owner reauthorization/token remediation and live synchronization remain separate pending tasks.
- Remaining blockers: full isolated PostgreSQL snapshot/idempotency/concurrency testing, provider-specific permission/error/retry tests, Meta `read_insights` and Instagram Insights authorization, Page `ANALYZE` access, App Review/Business Verification where required, and explicit production worker approval. Production readiness: **NOT READY**.

### Live Engagement Metrics consolidated validation — 2026-12-29

- Created isolated database `engagement_metrics_validation_20261229` in `pg-integration-20261228c`, restored `backups/production-release-prep-20261229-onboarding.dump`, and applied only migration 039. Existing counts remained 1 user and 0 leads. Snapshot foreign keys, uniqueness, status check, indexes, timestamps, retry fields, and lease columns verified. Migrations 036 and 038 were not applied.
- New focused tests: **4 passed** (`tests/test_engagement_metrics_remaining.py`). Covered permission/error non-fabrication, partial provider responses, default-disabled worker behavior, bounded interval configuration, and safe shutdown signaling. Previously accepted four metrics tests were not rerun.
- Added `scripts/sync_engagement_metrics.py`, an explicit periodic worker requiring `ENGAGEMENT_METRICS_SYNC_ENABLED=1`, an owner allowlist, and configurable interval. It is not started by the API. Dashboard summaries now consume persisted snapshot values when present while preserving the existing response shape and explicit unavailable fallback.
- Remaining gaps: full PostgreSQL snapshot concurrency/idempotency execution, comprehensive provider-specific permission/rate-limit retry classification, and Meta authorization. No live Meta calls, production migration, deployment, worker enablement, or production data change occurred. Isolated technical readiness: **PARTIAL / NOT COMPLETE**; live production readiness: **NOT READY**.

### Automatic Meta Lead Capture implementation — 2026-12-29

- Implemented locally: `meta_lead_routes.py`, `meta_lead_capture.py`, additive Lead provider fields in `models.py`, migration `038_add_meta_lead_ingestion.sql`, and `AUTOMATIC_META_LEADS_FRONTEND_HANDOVER.md`.
- Focused verification: **2 passed** (`tests/test_meta_lead_capture.py`) covering HMAC acceptance/rejection and non-fabricating field extraction. Venv import/compile checks passed for models, routes, processor, and main. No live Meta calls, Page subscriptions, production migrations, workers, or production data access occurred.
- Migration 038 remains unapplied. Migration 036 remains untouched; migrations 035 and 037 are preserved. Production readiness: **NOT READY** pending isolated PostgreSQL migration validation, expanded mocked processor tests, Meta permissions/App Review/Lead Access, Page subscription, and explicit worker/deployment approval.
- Official references: [Meta Webhooks getting started](https://developers.facebook.com/docs/graph-api/webhooks/getting-started/), [Meta Webhooks for Leads](https://developers.facebook.com/docs/graph-api/webhooks/getting-started/webhooks-for-leadgen/), and [Meta lead retrieval](https://developers.facebook.com/docs/marketing-api/guides/lead-ads/retrieving/).
- Focused tests: challenge/signature cases, duplicate/replay handling, durable acknowledgement, mocked Graph retrieval/field mapping, Facebook/Instagram payload variants, owner isolation, retry/dead-letter behavior, PII redaction, permission failures, and preservation of existing Lead tests. No tests or live subscriptions were run in this assessment.
- Estimate: 10–16 active engineering hours, excluding Meta approvals/operator setup. Automatic Meta Lead Capture is **NOT READY**; manual Lead Capture remains accepted and unaffected.
-
### Graph Explorer token debugger evidence - 2026-12-29

- Operator reported that one inspected Facebook Page Access Token and one inspected User Access Token both belonged to App ID `2220814485171940`, were valid at inspection, had approximately 54-55 minutes remaining, and showed `read_insights`, `instagram_manage_insights`, and existing publishing permissions. Neither token was extended.
- This evidence does **not** establish that the inspected tokens are the same tokens previously exposed, nor that either token was ever used in production. Identical expiry timestamps do not prove token identity or production provenance.
- Natural-expiry verification (`Valid=False`) remains pending. It requires waiting past the reported expiry and performing a later token-specific Meta validation; no token was retained, exported, logged, or validated in this session.
- Credential remediation and live metrics synchronization remain pending. Publishing and metrics workers remain disabled. No credentials were replaced, authorization was revoked, or live Meta request was initiated.
- Security status: **UNESTABLISHED**. The next approved action is either individual invalidation of each confirmed Explorer token through Meta's token-control UI, if available, or coordinated owner credential rotation with pre-persistence identity, permission, expiry, and read-only Insights validation.

### Final handover safety preparation - 2026-12-29

- Prepared [HANDOVER_MIGRATION_RECONCILIATION_20261229.md](HANDOVER_MIGRATION_RECONCILIATION_20261229.md), classifying 019, 030, 035, 037, and 039 as applied-but-unrecorded candidates requiring complete catalog-definition evidence before any transactional history correction. No history rows were inserted; migrations 036 and 038 remain unapplied.
- Prepared [RELEASE_HYGIENE_MANIFEST_20261229.md](RELEASE_HYGIENE_MANIFEST_20261229.md) for the clean Engagement Metrics release boundary. It excludes secrets, environment files, dumps, logs, temporary artifacts, test credentials, Facebook text-only/036, Automatic Meta Lead Capture/038, Privacy Policy draft, and unrelated pending modules.
- Scheduler safety review: the claim query considers only `pending`, due `retry_wait`, and expired `claimed` destinations. Expired Facebook Story uncertainty is finalized as reconciliation-required, and uncertain Facebook Video outcomes are not retryable. Current failed and reconciliation-required destinations therefore cannot be automatically reclaimed or republished by normal claim logic.
- Facebook Video post-marker classification remains a required safety-review item: deterministic pre-transport preflight failures must remain failed/local and never be retried as uncertain; any marker-present or ambiguous transport outcome must remain reconciliation-required. No source or production record was changed in this preparation.
- Final handover status: **NOT READY** pending approved migration-history reconciliation, final clean-release scan, credential remediation, and closure of the Facebook Video classification safety review.

### Final reconciliation and hygiene closure attempt - 2026-12-29

- Catalog comparison completed for 019, 030/031/035, 037, and 039. Columns, types, nullability, defaults, primary/unique keys, foreign keys, checks, indexes, and validation flags match the intended additive definitions; no triggers or migration-created functions were found. Existing business/profile and snapshot row counts remain zero.
- The migration runner uses only `(filename PRIMARY KEY, applied_at)` in `docker_migration_history`; it has no checksum, source hash, execution/reconciliation marker, or dependency metadata. Therefore history-only insertion would fabricate an execution record and cannot safely distinguish “schema reconciled” from “SQL executed.” No history rows were inserted. This is a **required-before-handover migration governance blocker**, not a schema blocker.
- The approved Engagement Metrics image scan confirmed migrations 036 and 038, Facebook text-only files, Meta Lead Capture files, Privacy Policy files, backups, logs, and test artifacts are absent. The clean staging manifest remains the release boundary; the original working tree was not changed or cleaned.
- Facebook Video classification: pre-transport `_PreflightError` is mapped to `FacebookVideoSubmissionError(uncertain=False)` and does not invoke HTTP transport; uncertain authorization, transport, and persistence outcomes remain reconciliation-required. The minimum remaining correction is diagnostic preservation of the original sanitized preflight code/detail through the generic `WorkerDatabaseError` translation. No source change was made because this review was read-only.
- Failed and reconciliation-required destinations remain outside normal claim eligibility; no destination was reset, retried, or modified.
- Status: **NOT READY** pending an approved migration-history governance decision, diagnostic-preservation correction/release decision, and credential remediation. Workers remain disabled.

### Migration governance and Video diagnostic correction - 2026-12-29

- Migration governance remains fail-closed: `docker_migration_history` is preserved as the historical execution record. Because it has only `filename` and `applied_at`, no checksum or reconciliation marker, no rows were inserted and no runner was enabled. The durable recommendation is a separate versioned reconciliation manifest/table with migration filename, source hash, verified schema hash, supersession, evidence reference, and `reconciled_not_executed` state; the runner must refuse to replay a migration when that state is present and refuse to proceed on hash/schema mismatch.
- Implemented local-only Facebook Video diagnostic preservation: `WorkerDatabaseError` can carry already-sanitized `diagnostic_code` and `diagnostic_detail`; the submission translation preserves those fields and retains the safe generic fallback for legacy errors. Sensitive exception text is never copied into the translated error.
- Focused test result: **2 passed** (`tests/test_facebook_video_diagnostic_preservation.py`). No accepted lifecycle tests were rerun and production was not changed.
- Operational classification: this correction is **observability-only**, not a scheduler safety correction. Deterministic pre-transport failures remain non-uncertain and do not invoke HTTP; uncertain transport/authorization/persistence outcomes remain reconciliation-required and non-retryable. The correction should be included in the next maintenance release, not used to rebuild or redeploy the current verified production image.
- Workers remain disabled. No migration, credential, destination, deployment, or live-provider action occurred.
- Remaining genuine blockers: approved migration-governance mechanism, maintenance-release decision for diagnostic preservation, and credential remediation/Insights authorization. No additional scheduler safety blocker was demonstrated.

### Final release decisions - 2026-12-29

- **Approved:** use a separate, versioned migration reconciliation baseline. Preserve `docker_migration_history` as the historical execution record; do not fabricate applied entries or timestamps.
- **Pending maintenance task:** implement and validate a reconciliation-aware migration runner with source/schema hashes, supersession handling, explicit `reconciled_not_executed` state, and fail-closed behavior. The general migration runner remains disabled until completion.
- **Approved deferral:** Facebook Video diagnostic preservation is deferred to the next maintenance release. Local source changes and **2 passing focused tests** are preserved but are not part of the current deployed image.
- The verified Engagement Metrics production image remains unchanged.
- Completed read-only migration, image hygiene, worker-state, privilege, and scheduler-safety review items are closed. Unresolved migration automation and credential-security issues remain explicitly open.
- Final source boundary is recorded in [FINAL_GITHUB_HANDOVER_SOURCE_MANIFEST_20261229.md](FINAL_GITHUB_HANDOVER_SOURCE_MANIFEST_20261229.md), distinguishing deployed code, deferred maintenance changes, and undeployed features.
- Final handover status: **NOT READY FOR GITHUB PUSH** pending credential remediation and completion of the approved migration-runner maintenance task.

### Facebook Text-only scheduler validation resumed - 2026-12-29

- Inspected `tests/test_publishing_scheduler_postgres.py`. Its bootstrap creates all prerequisite ORM tables first, then executes the migration-013 `publishing_groups` DDL before dependent `publishing_destinations`; the DDL is schema-qualified to the disposable schema. Static inspection found no evidence that a fixture correction should be made speculatively.
- The approved runner was invoked once. It stopped before schema initialization at the restricted database credential preflight (`0/8` tests executed). The available local admin credential was not accepted by `instagram_migration011_test`; no role privilege, schema, production data, or fixture was modified.
- The historical `42P01 publishing_groups` failure was not reproduced in this attempt because the runner could not reach bootstrap. Exact remaining blocker: operator must provide the existing restricted `instagram_test_runner` password or approve a disposable-only credential reset through the authorized migration role. No application or fixture correction is currently proven.
- Facebook text-only implementation and its accepted 19 tests/6 subtests remain preserved. Production deployment and Engagement Metrics staging were untouched.

### Facebook Text-only PostgreSQL scheduler validation completed - 2026-12-29

- Confirmed root cause: the historical scheduler fixture created the current ORM prerequisite tables, then applied only migration 013 for groups/destinations. Current scheduler code additionally requires the real additive schema from migrations 026, 029, 030, 031, 032, and 035; dependent tables were also being created before their migration-013 destination relation. This was a test-bootstrap incompatibility, not a production-schema defect.
- Minimal test-only correction: dependency-based exclusion of tables whose foreign keys target `publishing_groups`/`publishing_destinations`; application of the authoritative 026, 029-032, and 035 SQL to the disposable schema after 013; and valid synthetic Facebook Page eligibility evidence for the scheduler fixture. No dummy tables, weakened constraints, or production model changes were used.
- Scheduler runner result: **8/8 passed**, **0 failures**, **0 errors**, with disposable schema cleanup verified. Coverage includes claim/cancellation protection, scheduling, owner isolation, mocked submission routing, provider persistence, idempotency, and duplicate prevention.
- Temporary diagnostics were removed after verification. The restricted disposable role remained non-superuser/non-CREATEDB/non-CREATEROLE/non-BYPASSRLS; no production credential or database was accessed.
- Facebook Text-only isolated scheduler validation: **PASS**, while production deployment remains pending separate approval. Engagement Metrics production deployment and GitHub staging were untouched.

### Facebook Text-only release candidate preparation - 2026-12-29

- Clean staging: `.release-staging-facebook-text-20261229`, assembled from the verified Engagement Metrics staging boundary. The original working tree and GitHub handover staging were not modified.
- Candidate: `backend-backend:release-candidate-20261229-facebook-text`, image ID `sha256:6899f051ed020f64de2e17c2fa8f1e76111f718fc3a90acd3b71232de06400f8`.
- Included only Text-only changes: migration 036, nullable group/destination media bindings, Facebook Feed text validation, `/feed` submission, scheduler routing, and `FACEBOOK_TEXT_FRONTEND_HANDOVER.md`, while retaining the deployed Engagement Metrics/Onboarding baseline.
- Migration compatibility: 036 is additive/constraint-focused and depends on the existing publishing schema; it drops/recreates only the group text-feed, destination target, and destination text-scope constraints and drops `media_asset_id` nullability. It is compatible with the already deployed 035, 037, and 039 effects; 037/039 do not overlap its objects. Production migration 036 remains unapplied.
- Candidate validation: model/main imports and SQLAlchemy mapper configuration passed (`36` tables, `63` routes); disposable container startup passed; root HTTP 200 and OpenAPI HTTP 200. Workers were explicitly disabled. Image scan found migration 036 and no migration 038, Meta Lead Capture, Privacy Policy, deferred diagnostic test, secrets, dumps, or logs.
- Prepared production procedure, not executed: fresh backup/restore check; preserve current Engagement Metrics image as rollback; apply only migration 036 transactionally with `ON_ERROR_STOP`; verify constraints/data counts; deploy only the backend with `--no-deps --no-build` and disabled-worker override; verify health/OpenAPI/auth/CORS/data preservation; keep all workers disabled.
- Remaining approval requirements: explicit production migration/deployment approval, final operator review of the clean staging diff, and decision on whether Facebook Text-only should be enabled in production. No production mutation or live publishing occurred.

### Facebook Text-only protected-route validation - 2026-12-29

- The earlier HTTP 000 was caused by the disposable smoke container having already exited and no listener remaining on port 18036; it was not an application or route error.
- Recreated only the disposable candidate container from the approved image. Root endpoint returned **200**, `/publishing/history` returned **401** unauthenticated, and OpenAPI returned **200**.
- OpenAPI contained `/publishing/create`; the Text-only media contract is present in the candidate schema. Worker-related flags were present and explicitly disabled in the disposable configuration.
- Candidate status: **READY FOR SEPARATE PRODUCTION MIGRATION/DEPLOYMENT APPROVAL**. No production migration, deployment, credential change, worker activation, live publishing, or GitHub operation occurred.

### Facebook Text-only production migration and deployment - 2026-12-29

- Fresh binary-safe backup: `backups/production-facebook-text-20261229-binary.dump` (200,612 bytes). `pg_restore --list` succeeded and restore into disposable `facebook_text_restore_20261229` succeeded with preserved counts: 1 user, 24 posts, 12 media assets.
- Migration 036 applied only, transactionally, with `ON_ERROR_STOP` using the authorized migration role. No general runner, migration 038, or migration-history row was executed/inserted. The existing history record remains unchanged.
- Verified production schema: `publishing_groups.media_asset_id` and `publishing_destinations.media_asset_id` are nullable; `ck_publishing_group_text_feed`, `ck_publishing_target`, and `ck_publishing_text_scope` are validated. Existing runtime table privileges remain intact.
- Rollback image: `backend-backend:rollback-20261229-facebook-text`, ID `sha256:a030118746eb4a1062b98515b7e0c8d36a9f54ba5c3a5d4bc4e5ee6b395ac2ab`.
- Deployed candidate: `backend-backend:release-candidate-20261229-facebook-text`, ID `sha256:6899f051ed020f64de2e17c2fa8f1e76111f718fc3a90acd3b71232de06400f`; backend healthy.
- Post-deployment verification: root 200, OpenAPI 200, protected `/publishing/history` 401, Text contract present in OpenAPI. Existing counts preserved: 1 user, 24 posts, 12 media assets, 24 destinations, 1 active Facebook credential, 1 active Instagram credential, 0 engagement snapshots, 0 business profiles.
- Effective worker flags all remain `0`: scheduler, Facebook Video, Facebook Reel, Instagram Story, Engagement Metrics, and generic worker. No live post, Meta request, credential change, or retry occurred.
- Production status: **DEPLOYED AND READY FOR SEPARATE CONTROLLED LIVE TEXT-POST APPROVAL**. Migration-history governance remains open; migration 036 was intentionally not inserted into the historical runner table.

### GitHub handover staging refreshed - 2026-12-29

- Updated isolated worktree `D:\Backend\github-handover-staging-20261229` from the clean Facebook Text staging boundary. It now includes the deployed Text-only source, migration 036, and approved frontend handover documentation, while retaining the accepted Engagement Metrics, Onboarding, Campaign, AI Quota, Library, Monitoring, Dashboard, Story, Reel, and Video source boundary.
- Added production migration evidence to `HANDOVER_MIGRATION_RECONCILIATION_20261229.md`: migration 036 is schema-applied and verified but intentionally absent from `docker_migration_history`; migration 038 remains unapplied.
- Updated `FINAL_GITHUB_HANDOVER_SOURCE_MANIFEST_20261229.md` with the deployed Text candidate and image ID.
- Staging hygiene scan found no environment files, backups, dumps, logs, temporary artifacts, Meta Lead Capture files, Privacy Policy, or deferred Video diagnostic test. Original working tree and pending implementations remain untouched.
- No commit, push, test rerun, build, migration, credential change, worker activation, or live Meta operation occurred during staging refresh.

### Read-only migration reconciliation and backend security review - 2026-12-29

- Production identity verified read-only as database `socialmedia_docker` using runtime role `socialmedia_runtime`. Runtime role is not superuser, CREATEDB, or CREATEROLE. No migration or data mutation was performed.
- `docker_migration_history` records migrations 000-018 and 032-034. It does not record 019, 030, 035, 037, or 039. Schema inspection confirms `campaign_budgets` (019), the Story acknowledgement constraint family (030/035), `business_profiles` (037), and `engagement_metric_snapshots` (039) exist. These are classified **applied but unrecorded**, not safe to “repair” by inserting history rows without an approved reconciliation procedure. Migration 035's deployed constraint permits confirmed Stories with `published` or `expired` status.
- Migrations 036 and 038 remain unapplied: no corresponding Facebook text-only or Meta lead-ingestion schema objects were found. No migration history was altered.
- `business_profiles` and `engagement_metric_snapshots` currently contain zero rows; existing core records were not modified. Snapshot schema, owner foreign key, status check, uniqueness key, timestamps, retry fields, and lease fields are present.
- Effective disabled-worker override remains configured for scheduler, Facebook Video/Reel, Instagram Story, generic worker, and Engagement Metrics synchronization. No publishing, lead-processing, or metrics worker was enabled.
- Security review found session/CSRF and credential-owner binding paths in source, CORS credentials enabled with configured origins, encrypted credential storage helpers, signed media capability delivery, and webhook signature handling. No secret values were printed or copied. The working tree contains many untracked backups, logs, diagnostics, and temporary artifacts; this is a **required-before-handover hygiene finding** unless the release process excludes them, as the production image/.dockerignore must remain the authoritative boundary.
- Facebook Video post-marker deterministic preflight classification remains a **required-before-handover safety review item**; no destination was retried and no production state was changed. Credential provenance remains **UNESTABLISHED** pending controlled remediation.
- Overall security/migration status: **NOT READY for final handover** until migration-history reconciliation is formally documented, release-artifact hygiene is confirmed, and credential remediation is approved and completed. No corrective action was taken in this read-only review.
