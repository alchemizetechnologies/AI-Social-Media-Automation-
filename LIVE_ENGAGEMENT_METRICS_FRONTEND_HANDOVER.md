# Live Social Media Engagement Metrics

Status: implementation prepared for isolated validation only. Automatic synchronization is disabled unless `ENGAGEMENT_METRICS_SYNC_ENABLED=1` is explicitly enabled in an approved worker.

Existing Monitoring endpoints remain unchanged: `GET /monitoring/posts`, `GET /monitoring/summary`, and `GET /monitoring/posts/{destination_id}`. Published rows now have an additive `metrics` object when snapshots exist. Each metric is `{status, value, reason, captured_at}`.

Statuses are `available`, `unsupported`, `unavailable`, `permission_required`, `expired_credential`, `stale`, or `failed`. Missing metrics are `null`, never zero. Reach and impressions are not added together, and likes/reactions are not double-counted.

Migration: `039_add_engagement_metric_snapshots.sql`; it is additive and must not be applied in production without approval. Meta access requires owner-bound credentials and the applicable Insights permissions: Facebook `read_insights` with Page `ANALYZE`; Instagram Insights permission and an Instagram Professional account. Existing publishing permissions are insufficient.

The processor uses the configured Graph API version and provider IDs already persisted on published Posts. It must handle permission errors, expired credentials, rate limits, retries, stale snapshots, and unsupported content metrics without fabricating values. No live provider calls were made for this implementation.

## Worker command

`ENGAGEMENT_METRICS_SYNC_ENABLED=1 ENGAGEMENT_METRICS_OWNER_IDS=<owner-id> ENGAGEMENT_METRICS_INTERVAL_SECONDS=3600 python scripts/sync_engagement_metrics.py`

The worker is separate from the API, requires an explicit owner allowlist, supports bounded interval scheduling and SIGINT/KeyboardInterrupt shutdown, and is not enabled by default. Dashboard `engagement_metrics` now consumes persisted verified snapshots; unavailable metrics remain explicit and provider-reported zero remains `0`.

Technical validation is complete in isolation: the PostgreSQL concurrency and provider-error validation file passed 3 tests. Live Meta authorization and production rollout remain pending.

The prepared OAuth scope delta is additive: Facebook Page connection requests add `read_insights`; Instagram connection verification adds `instagram_manage_insights` while retaining `instagram_basic` and `instagram_content_publish`. Existing stored credentials are not replaced automatically. A reconnect must complete successfully and pass permission diagnostics before an operator-approved replacement.

Permission diagnostics now report Facebook `read_insights` as `granted`, `declined`, or `not_returned`, and Instagram reports `authorized`, `permission_required`, or `expired_credential`. These metrics-only states do not block existing publishing connections.

## Credential replacement safety

1. Invalidate the exposed Graph Explorer test tokens in Meta; never use them for backend credentials.
2. Start the existing owner-scoped OAuth flow and request the additive scopes.
3. Verify the returned permissions and Page/Professional-account ownership server-side.
4. Validate a read-only Insights request with the newly issued token.
5. Store the new token through the existing encrypted credential helper only after validation succeeds.
6. Retain the old credential until the new record is confirmed; revoke the old token only through the approved Meta/operator procedure.

## Accepted v27.0 evidence mapping

Facebook evidence maps nested `reactions.summary.total_count` and `comments.summary.total_count` to genuine zero-capable values. `post_media_view` is a separate lifetime `views` value. An omitted `shares` field remains unavailable. The canonical Facebook object is the persisted Page Post ID `1476639612199659_122120105679558008`; no alternate ID is inferred.

Instagram `like_count`, `comments_count`, and `reach` preserve provider-reported zero values. Account/media daily and lifetime periods must remain distinct snapshots and must not be summed into unique audience reach.

The provider-normalization correction was validated by 3 new focused tests. No live request was repeated.

## Controlled authorization and rollout

1. Invalidate the exposed Graph API Explorer testing tokens in Meta immediately; do not reuse or record them.
2. Reauthorize each owner through the existing backend OAuth flow with the approved Insights scopes. Store only the newly issued encrypted credential through the existing credential helpers; do not disconnect or overwrite unrelated publishing credentials until replacement authorization succeeds.
3. Confirm Facebook `read_insights` and Page `ANALYZE`, and Instagram Insights permission on the Professional account.
4. Back up production, apply migration 039 only, verify constraints and counts, then deploy the approved backend.
5. Run owner-scoped read-only synchronization for a controlled allowlist, verify Monitoring/Dashboard snapshots, and activate `scripts/sync_engagement_metrics.py` only with an explicit owner allowlist and interval.
6. Disable the worker and preserve snapshot/error evidence if any provider result is uncertain.

Remaining live gaps are content-type-specific verification for Facebook video/reel/story Insights and Instagram video/reel/story Insights, plus permission approval and credential reauthorization. No provider metric should be represented as zero unless Meta returned zero.
