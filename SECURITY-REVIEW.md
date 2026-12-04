# Facebook Video Delivery Security Review

## Scope and method

Read-only review of `facebook_video_delivery.py`, `main.py`, `media_storage.py`,
`facebook_video_worker.py`, `tests/test_facebook_video_delivery.py`,
`tests/test_media_features.py`, and `.env.example`.

No files, databases, migrations, or secrets were accessed or changed during the
review. No tests or Meta API requests were run. The review request ended during
item 9, so no additional clauses were inferred.

## Findings

| # | Severity | File | Lines | Finding | Confidence |
|---|----------|------|-------|---------|------------|
| 1 | 🟡 MEDIUM | `facebook_video_delivery.py` | 303-321 | A capability remains valid after most terminal job states and after the Facebook Page connection is deactivated. The resolver rejects only `cancelled` and does not check whether the owner/Page credential is active. | 9/10 |
| 2 | ⚪ LOW | `main.py` | 3081-3091 | The public static-file guard denies paths ending in `.mp4`, but encoded/traversal variants and alternate in-root symlinks with a non-MP4 name were not verified. No remote exploit path was established. | 7/10 |

### Recommended remediation

1. In `resolve_facebook_video_delivery_asset`, reject terminal jobs and verify
   the owner-specific Page connection is still active before serving a
   capability. Preserve the existing generic response for invalid capabilities.
2. Verify static path normalization and symlink behavior with focused tests.
   Prefer storing video files outside the public static root or serving images
   through an explicit allowlist that cannot expose video content via an alias.

## Checklist

| Item | Status | Evidence |
|---|---|---|
| 1. HMAC-SHA256 and constant-time comparison | PASS | `facebook_video_delivery.py:233-238` |
| 2. Dedicated secret validation and purpose separation | PASS | `facebook_video_delivery.py:58-72, 157-171, 267-268`; `.env.example:18-19`. Entropy depends on deployment configuration. |
| 3. Expiration and malformed capability handling | PASS | `facebook_video_delivery.py:219-298`; expired and tampered-token tests in `tests/test_facebook_video_delivery.py:183-206` |
| 4. Owner, Page, job, and media binding | PASS | `facebook_video_delivery.py:91-112, 124-145`; mismatch tests in `tests/test_facebook_video_delivery.py:208-248` |
| 5. Job states and Page disconnection | FAIL | Resolver only rejects `cancelled`; it does not check terminal states or active credentials: `facebook_video_delivery.py:303-321` |
| 6. Cross-user authenticated preview | PASS | Owner filter in `main.py:1774-1800`; tests in `tests/test_facebook_video_delivery.py:262-280` |
| 7. Public static video access and path variants | NEEDS VERIFICATION | `.mp4` suffix guard in `main.py:3081-3091`; current test checks a direct `.mp4` path only: `tests/test_facebook_video_delivery.py:307-328` |
| 8. File integrity and replacement during snapshot | PASS | Worker file validation in `facebook_video_worker.py:310-400`; copied snapshot is re-hashed in `facebook_video_delivery.py:327-374`; modified-file test in `tests/test_facebook_video_delivery.py:250-260` |
| 9. Snapshot cleanup | PASS (visible clauses only) | Snapshot closes on copy/validation errors in `facebook_video_delivery.py:363-374`; HEAD, invalid-range, stream-finally, and background cleanup in `main.py:1676-1691, 1719-1725, 1753-1766` |

## Verification limits

- Tests were not run as part of this read-only review.
- The item 9 checklist text was truncated after “exceptions and interrupted”;
  cleanup assessment covers the visible success, exception, and interruption
  cases only.
- An unguessable capability URL is a bearer credential until it expires. The
  reviewed code redacts its query from the ASGI scope, but external proxy/CDN
  access logs still require query-parameter redaction.

## Remediation and deployment logging requirements

The terminal-job/Page-credential and static-path findings above were addressed
in the subsequent delivery-hardening work. Public static media now permits
safe JPEG/PNG basenames only and verifies image signatures; MP4 content remains
unavailable through that route. Legacy local video posts without an owned
`MediaAsset` binding are intentionally not given a compatibility file route:
the post row alone does not bind a storage file to a registered owner, size,
and SHA-256 digest. Such videos fail closed unless separately reviewed and
registered through a separately approved process that can verify the original
owner and file contents; this work does not perform that registration.

The ASGI middleware removes the capability query from the scope, and the
application installs a Uvicorn access-log filter that omits query strings for
the delivery route and requests carrying a `cap` parameter. Error responses
remain generic and the delivery route does not redirect with the capability.
These controls do not apply before traffic reaches the application:

- **Reverse proxies:** log the URI path only; do not log the full request
  target, query string, or arguments for video delivery requests. For Nginx,
  prefer `$uri` over `$request`, `$request_uri`, or `$args`.
- **CDNs:** redact or omit the `cap` query parameter in access logs, analytics,
  traces, and error reports. Honor the origin's `Cache-Control: private,
  no-store` response and do not cache capability responses.
- **ngrok/tunnels:** disable request inspection or traffic logging where
  possible; otherwise restrict access and retention and ensure the `cap`
  query is redacted before logs or traces are exported.

Capability URLs are bearer credentials until their 15-minute expiry. Operators
must apply these upstream controls independently of the application filter.

Facebook video publication verification reads the connected Page's Feed.
Page connection authorization must include `pages_read_user_content` alongside
the existing publishing permissions; when a Login Configuration ID is used,
configure that permission in Meta's Login Configuration. Permission
diagnostics report missing grants without disabling existing photo publishing.
Already-stored Page credentials are not assumed to include a newly granted
permission; reconnect the Page to issue and store a credential with the grant.
Video publication is recorded only when the Page Feed confirms the exact
persisted video attachment, Page identity, published state, post ID, and
permalink. A direct Video status response alone is not publication evidence.
