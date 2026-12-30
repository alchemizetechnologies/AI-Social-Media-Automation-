# Final GitHub handover source manifest

Prepared for review only. No commit or push was performed.

## Deployed and approved

- Verified Onboarding baseline.
- Story-expiry correction and migration 035.
- Engagement Metrics implementation and migration 039.
- Facebook Text-only publishing and migration 036, deployed with the OAuth safety correction as `backend-backend:release-candidate-20261229-facebook-oauth-safety`, image ID `sha256:8e35775a485b3152f141f08b603e9d72e73f85bec6531bc6d8d441f4fcc2a0df`.
- Facebook/Instagram Insights scope and permission diagnostics included in the verified Engagement Metrics release.
- Existing authentication, tenant isolation, publishing, Campaign, AI Quota, Library, Lead Capture, Monitoring, Dashboard, and Onboarding functionality accepted by prior evidence.
- Persistent approved deployment configuration keeps publishing, reconciliation, metrics, lead-processing, and auto-sync execution disabled. The safe backend startup command is `docker compose -f docker-compose.yml -f docker-compose.facebook-oauth-safety.override.yml up -d --no-deps --no-build backend`.

## Local maintenance changes, not deployed

- Facebook Video diagnostic-preservation correction in `facebook_video_worker.py` and `facebook_video_submission.py`.
- Focused diagnostic tests in `tests/test_facebook_video_diagnostic_preservation.py` — 2 passed.
- These changes are deferred to the next maintenance release.

## Governance maintenance, not implemented/deployed

- Versioned migration reconciliation baseline and reconciliation-aware migration runner.
- The existing `docker_migration_history` remains the historical execution record.
- The general migration runner remains disabled until reconciliation states, source/schema hashes, supersession handling, and fail-closed behavior are implemented and validated.

## Explicitly excluded / undeployed

- Automatic Meta Lead Capture and migration 038.
- Privacy Policy draft endpoint.
- Customer Admin and frontend authentication changes on hold.
- Secrets, environment files, credentials, backups, dumps, logs, temporary files, test artifacts, and unrelated working-tree changes.

## Release rule

Build and push only from a clean reviewed staging workspace assembled from this manifest. Do not use the contaminated working tree as a release context.
