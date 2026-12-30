# Facebook Text-Only Publishing Handover

Status: implementation complete locally; production deployment is not approved or performed.

## Endpoint

`POST /publishing/create`

Required headers:

- Existing authenticated session or approved Bearer authentication.
- Existing CSRF header for cookie-authenticated browser requests.
- `Idempotency-Key: fb-text-<unique-value>`.

Payload:

```json
{
  "caption": "Short Facebook text post",
  "media_type": "text",
  "content_intent": "feed",
  "facebook_page_id": "1476639612199659",
  "scheduled_at": "2026-12-30T10:00:00Z"
}
```

The API permits `scheduled_at` to be omitted/null for immediate scheduler processing. For the controlled live test, `scheduled_at` must instead be an explicit future UTC timestamp so destination creation cannot become immediately eligible. Do not send `media_asset_id`, `media_url`, or `image_url` for text-only posts.

## Response and status

The endpoint returns the existing publishing-group representation with a Facebook destination. Poll `GET /publishing/{id}` and `GET /publishing/history` using the existing authenticated flow. On success, the destination and post become `published`; the post contains `facebook_post_id` and `facebook_permalink`, and the group receives `completed_at`.

## Validation

- Empty/whitespace captions: HTTP 422.
- Instagram text-only requests: HTTP 422; text publishing is Facebook feed-only.
- Text Stories and text Reels: HTTP 422.
- Media-backed image/video/reel/Story requests retain their existing mandatory asset and URL validation.
- The Page must belong to the authenticated tenant and have valid owner-specific credentials.
- Reusing an `Idempotency-Key` with a different request returns HTTP 409.

## Frontend checklist

- Generate a unique `Idempotency-Key` per intended post.
- Render the normal scheduled/immediate publishing status from the existing group and destination response.
- Treat `reconciliation_required` as non-retryable until the provider outcome is inspected.
- Never place Page tokens or credentials in frontend code or browser bundles.

## Verification state

- Focused schema/provider tests: 6 passed; previously accepted implementation validation: 19 tests and 6 subtests passed.
- Migration 036: applied successfully to a disposable restore of `production-release-prep-20261229-video-diagnostics.dump`; 21 existing posts and 21 existing groups remained valid, with zero null media bindings before migration.
- Automatic PostgreSQL scheduler lifecycle with mocked Meta transport: 8/8 passed with isolated schema cleanup. The fixture uses authoritative migrations 013, 026, 029-032, and 035 plus valid synthetic eligibility evidence; no production schema or credentials were used.
- Production migration/deployment/live publishing: not performed.
