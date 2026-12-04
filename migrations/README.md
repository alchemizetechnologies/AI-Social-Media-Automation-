# PostgreSQL migrations

`postgres/001_add_instagram_publishing.sql` is an additive PostgreSQL migration. It
adds nullable Instagram publishing fields, a nullable publish-attempt timestamp,
and a partial unique index. Existing `posts` rows are preserved; their new fields
remain `NULL`.

Before applying it, back up the target PostgreSQL database and confirm that it is
the intended database. Get explicit approval before running the migration. It
does not update, delete, or recreate existing posts. Apply it with `psql` and
stop on the first SQL error:

```powershell
psql -h localhost -p 5432 -U postgres -d socialmedia -v ON_ERROR_STOP=1 -f migrations/postgres/001_add_instagram_publishing.sql
```

The migration has not been run as part of implementation. Do not run MySQL
migration scripts for this change.

The publishing endpoint also requires `INSTAGRAM_PUBLISH_API_KEY` in the
project's `.env`. Set a strong, independently generated value and send it as the
`X-Instagram-Publish-Key` request header. This key is separate from the Instagram
access token.

## Legacy Facebook publishing warning

`postgres/002_add_facebook_publishing.sql` adds nullable Facebook post ID,
permalink, and publish-attempt fields to `public.posts`, plus a partial unique
index for non-NULL Facebook post IDs. It does not update, delete, or recreate
existing rows.

Facebook photo publishing, cross-post, and retry now resolve credentials from
the persisted `posts.facebook_page_id` and the post owner's active encrypted
Page connection. They do not use the global `FACEBOOK_PAGE_ID` or a global Page
access token. Facebook video publishing remains unsupported.

Facebook Page access tokens are stored encrypted per owner and Page in
`facebook_page_credentials`; `FACEBOOK_PAGE_ACCESS_TOKEN` is obsolete and is
not read by the current application. The global publishing key and Graph API
version remain application-level configuration, not account selectors.

### Owner-specific Facebook Page target selection

`POST /posts/create` accepts `facebook_page_id`. It is required for a new
Facebook post and optional for an Instagram post. When supplied, the API
validates that the Page belongs to the authenticated internal user and that
the connection is active with encrypted credentials before persisting it.
Creation, post history, and post detail responses include `facebook_page_id`;
they never include credentials.

`PUT /posts/{post_id}/facebook-target` accepts
`{"facebook_page_id": "..."}` to assign a target to an eligible legacy post
whose target is still `NULL`. The operation requires the post owner, validates
the same active owner-specific connection, and atomically refuses posts with
an existing target, a Facebook publish attempt, an uncertain outcome, or a
recorded Facebook post ID. Cookie-authenticated requests retain the existing
CSRF requirement.

Legacy posts are not backfilled. A Facebook publish or Facebook retry request
for a post without an explicit target fails closed before contacting Meta.

The Instagram publishing endpoint is disabled until owner-specific Instagram
connections are implemented. It does not use the shared global Instagram
credentials and returns an error before any Instagram publishing request.

If a Page is disconnected after a publishing request has passed its final
credential check, an already in-flight Meta request may still complete. The
application cannot revoke a token already sent with an in-flight request, and
disconnection must not be interpreted as cancelling that request.

## Legacy Instagram Graph API configuration

The authenticated Instagram publishing endpoint is intentionally disabled
until owner-specific Instagram credentials and target selection are
implemented. Configuring the legacy global Instagram credentials does not
enable publishing through that endpoint; it fails closed before making an
Instagram publishing request. The separate operator reconciliation utility is
read-only and still uses those legacy credentials.

The legacy Unified Login integration and reconciliation utility use
`INSTAGRAM_GRAPH_API_VERSION=v27.0`; unsupported versions are rejected instead
of making unversioned requests. `v27.0` is the latest version listed in Meta's
[Graph API changelog](https://developers.facebook.com/documentation/development/graph-api/changelog/)
as of November 25, 2026.

The legacy integration uses Meta's API with Unified Login: its host is
`graph.facebook.com`, its credential is a Business Integration System User
access token, and the path uses the shared Instagram professional account ID.
The former publishing flow required `instagram_basic` and
`instagram_content_publish`. Do not substitute an Instagram Login token, which
uses `graph.instagram.com` and different permission names.

For historical publishing attempts, if a container ID was saved before
`instagram_publish_started_at` is set, the endpoint can resume that same
container after checking its status. It does not create another container in
that recovery path. Posts with a publish-attempt timestamp or saved media ID
remain blocked from retry to avoid duplicate publishing.

## Facebook Page publishing requirements

The Page publishing endpoint uses a Page access token and `/{page-id}/photos`.
Meta requires the Page `CREATE_CONTENT` task and the `pages_manage_posts`,
`pages_read_engagement`, and `pages_show_list` permissions. A successful read
of the Page does not prove that the token has publishing permission.

## Media uploads, user identity, and post history

`postgres/003_add_media_user_and_timestamps.sql` adds the authenticated-user,
media-type/URL, per-platform status, and UTC timestamp columns. It keeps the
legacy `image_url` column and all existing publishing markers. It does not
backfill `media_url` from `image_url`; existing rows receive
`media_type='unknown'`. User identity, creation time, publication time, and
per-platform statuses remain `NULL` when they cannot be reliably inferred. The
migration does not reset post statuses or publishing timestamps. Legacy rows
without a verified owner remain excluded from user-scoped reads and cannot be
published through authenticated routes. No legacy ownership or media backfill
is performed.

Back up PostgreSQL and review the SQL before applying it. This migration has
not been run:

```powershell
psql -h localhost -p 5432 -U postgres -d socialmedia -v ON_ERROR_STOP=1 -f migrations/postgres/003_add_media_user_and_timestamps.sql
```

Post creation, upload, read, and publishing routes continue to accept verified
OIDC Bearer access tokens. Set `OIDC_ISSUER` and `OIDC_AUDIENCE` to the
provider's exact issuer and API audience, and ensure the signed token includes
`sub` and the configured `OIDC_NAME_CLAIM` (default: `name`). Facebook Login is
also available through `GET /auth/facebook/login` and
`GET /auth/facebook/callback`. Configure `FACEBOOK_APP_ID`,
`FACEBOOK_APP_SECRET`, `FACEBOOK_OAUTH_REDIRECT_URI`,
`FACEBOOK_GRAPH_API_VERSION`, and a random `BACKEND_SESSION_SIGNING_KEY` of at
least 32 bytes. For Facebook Login for Business, set
`FACEBOOK_LOGIN_CONFIG_ID` to the ID of the intended Business Login
configuration. With this value set, the authorization request sends
`config_id`, `response_type=code`, and
`override_default_response_type=true`; it does not send `scope`, because
permissions are selected in the Meta configuration. Select only the supported
permissions needed by the app. In Facebook Login for Business,
`public_profile` must be included with at least one other supported business
permission. The callback authenticates the verified Facebook profile only; it
does not retrieve Pages or require the account to have access to a configured
Page. If the selected Business Login configuration requires Page access or
asset selection for identity login, use a separate identity-oriented
configuration.

If `FACEBOOK_LOGIN_CONFIG_ID` is unset, the backend retains the standard
Facebook Login request with `scope=public_profile,pages_show_list` for existing
deployments. The callback does not call `/me/accounts` or require Page access.
The redirect URI must be the exact HTTPS callback registered in Meta Developer
settings.

After a successful callback, the backend issues a one-hour, signed,
HttpOnly/Secure session cookie and a CSRF token cookie. State-changing
requests authenticated by the session must send the CSRF cookie value in the
`X-CSRF-Token` header. The session ID is also tracked server-side so logout
revokes it immediately. Ensure
`postgres/004_add_backend_sessions.sql` has been applied before deploying:

```powershell
psql -h localhost -p 5432 -U postgres -d socialmedia -v ON_ERROR_STOP=1 -f migrations/postgres/004_add_backend_sessions.sql
```

The Meta user access token is used only to fetch the verified profile and is
not stored. Facebook login remains an identity-only flow. Facebook Page
connection uses a separate authenticated flow and configuration described
below. The Facebook provider user ID is namespaced by the Meta app ID. The
verified Facebook identity and verified OIDC `(issuer, sub)` are mapped to
internal users; OIDC Bearer authentication remains enabled. Never send Meta,
Page, or Instagram access tokens from a client to this backend or place them
in query strings or logs. Outbound Graph API calls use the access token only
in the Authorization header.

## Internal identity foundation

`postgres/005_add_internal_identity_foundation.sql` adds the `users` and
`user_identities` tables, plus nullable `posts.owner_user_id` and
`backend_sessions.internal_user_id` foreign keys to `users.id`. Identity
uniqueness is scoped by provider, authority (such as an OIDC issuer or
Facebook app context), and provider subject. It preserves the existing `user_id`
columns and does not assign owners to any existing posts or sessions. The
migration does not alter publishing fields or publishing state. At login, code
resolves only the exact verified provider, authority, and subject tuple. It
does not link accounts using email, name, or display name. Different provider
identities remain separate internal users unless a trusted explicit linking
process is implemented; no such user-facing linking process is currently
provided.
User and identity IDs are UUIDv4 strings generated by the application; the
migration intentionally defines no database-side UUID default, so direct SQL
inserts into either table must provide an ID. The `created_at` columns have a
`CURRENT_TIMESTAMP` server default. Facebook session cookies now carry the
internal user ID and the server-side session row must match both that ID and
the provider ID. Cookies issued before this change do not contain the internal
ID and must be replaced by logging in again.

Both migration 003 and migration 005 must be applied to a database before
deploying code that uses their columns. Back up and verify the target
PostgreSQL schema before applying either migration. Migration 005 has not been
applied to the reported database:

```powershell
psql -h localhost -p 5432 -U postgres -d socialmedia -v ON_ERROR_STOP=1 -f migrations/postgres/005_add_internal_identity_foundation.sql
```

Meta documents the server-side authorization-code exchange as a GET request
with `client_secret` and `code` query parameters. The application follows that
contract and redacts those values from exchange-failure logs. Do not log the
unredacted outbound request URL. This exception is only for the OAuth code
exchange; access tokens remain out of URLs and logs.

`POST /media/upload` accepts multipart JPEG/PNG images or MP4 video. The
authenticated caller can request `media_type=image`, `video`, or `reel` as a
form field. Image uploads are limited to 8,000,000 bytes, standard videos to
100,000,000 bytes, and Reels to 300,000,000 bytes. Instagram image posts require
JPEG; Facebook Page images accept the supported image URL. Video uploads use
MP4. Although upload metadata supports video and Reel types, API publishing
routes currently accept only verified image posts. Unknown legacy media is
rejected before any Meta request or publish-state change. Video/Reel publishing
and Facebook Page video publishing return HTTP 501 until those features are
enabled.

Uploaded files are stored under `MEDIA_STORAGE_DIR` (default:
`uploaded_media/`) and served from `/media/{random_filename}`. Set
`PUBLIC_MEDIA_BASE_URL` to the deployed service's public HTTPS origin before
uploading. `localhost`, private IPs, and local hostnames are rejected because
Meta cannot fetch them. The local FastAPI server is not publicly reachable by
Meta, so media upload remains disabled until deployment and this setting are
configured. Do not expose this directory through a different unauthenticated
path or use predictable filenames.

`POST /posts/create` accepts `media_type`, `media_url`, caption, and platform;
the legacy `image_url` input remains supported for image posts. The server
sets `user_id` to the verified provider ID, `owner_user_id` to the resolved
internal user ID, and `user_name` from the signed name claim. Clients cannot
choose the owner. Post history, detail, publishing, retry, and Facebook
cross-post operations require that internal owner; legacy rows with
`owner_user_id IS NULL` remain inaccessible and are never automatically
assigned. Timestamps for new posts are stored in UTC and returned as ISO 8601
strings; historical rows without known timestamps are left `NULL`, not
assigned fabricated dates.

Do not pass `.env` tokens or passwords in API bodies, URLs, logs, or support
messages. Instagram/Facebook publishing still requires the existing separate
publishing keys in addition to the OIDC Bearer token.

## Operator-only reconciliation

There is no public recovery endpoint. The local command
`reconcile_instagram.py` requires the separate
`INSTAGRAM_RECONCILIATION_API_KEY` from `.env`, entered through a hidden prompt.
It also requires `--owner-user-id`; reconciliation is refused unless that
internal owner ID matches the post. This operator-only check does not assign
ownership to legacy posts.
For a row with a saved Media ID it only fetches and saves the permalink. For an
ambiguous publish with no saved Media ID, an operator must provide the Media ID
after verifying the Instagram account; the command checks that it appears in the
connected account's recent media, matches the stored caption and is newer than
the recorded publish attempt, then asks for explicit confirmation. The command
never creates a container or calls `media_publish`. Unmatched or ambiguous cases
remain blocked for manual review.

Example invocation (the operator key is prompted, not passed on the command
line):

```powershell
python reconcile_instagram.py --post-id 42 --owner-user-id <internal-user-uuid>
python reconcile_instagram.py --post-id 42 --owner-user-id <internal-user-uuid> --media-id <verified-media-id>
```

### Confirmed Facebook retry recovery

`reconcile_facebook_retry.py` is an operator-only, non-publishing command for a
confirmed Facebook failure on an Instagram image post. It requires the separate
`FACEBOOK_RECONCILIATION_API_KEY` from `.env`, entered through a hidden prompt,
and an exact post-specific confirmation after checking the Facebook Page. It
only accepts a published Instagram image with an Instagram media ID,
`facebook_status='failed'`, a saved Facebook attempt timestamp, and no Facebook
post ID. It atomically clears that attempt marker and records the prior
timestamp and operator in `facebook_retry_recoveries`; it does not call either
platform API or modify Instagram state.

Apply `postgres/006_add_facebook_retry_recoveries.sql` after backing up and
reviewing the target database. The migration is additive and has not been run
automatically. Set `FACEBOOK_RECONCILIATION_API_KEY` in `.env`, then run:

```powershell
python reconcile_facebook_retry.py --post-id 20
```

After recovery, the existing `POST /posts/{post_id}/retry/facebook` endpoint
must be called separately with its normal authentication and publishing key.
Its atomic claim allows only one retry; a subsequent failed or uncertain
attempt remains blocked. This recovery does not republish Instagram.

## Encrypted Facebook Page credentials

`postgres/007_add_facebook_page_credentials.sql` additively creates the
`facebook_page_credentials` table. It references existing internal users and
stores only encrypted Page access-token bytes, a key version, and optional
expiry metadata. It does not update or remove users, identities, sessions,
posts, or prior migration data. Migration status is deployment-specific; verify
it before deploying code that depends on the table.

The application encryption layer uses AES-GCM with a fresh nonce and binds
ciphertext to the internal user ID and Page ID. Before storing credentials,
provision `FACEBOOK_PAGE_TOKEN_ENCRYPTION_KEY` through the deployment's secret
manager as a base64-encoded 32-byte key. Keep it separate from
`BACKEND_SESSION_SIGNING_KEY`; never log, commit, or expose its value. The
encryption version column supports future key rotation.

Review and back up the target PostgreSQL database before applying this
migration:

```powershell
psql -h localhost -p 5432 -U postgres -d socialmedia -v ON_ERROR_STOP=1 -f migrations/postgres/007_add_facebook_page_credentials.sql
```

Facebook authentication does not populate this table. Facebook photo
publishing, cross-posting, and retry now retrieve credentials scoped to both
the post owner's internal user ID and the persisted Page target.

## Facebook Page connection foundation

`postgres/008_add_facebook_page_connections.sql` is an additive database and
model foundation for authenticated per-user Facebook Page connections. It
adds Page display-name and active-state metadata, permits encrypted Page-token
removal only when a connection is inactive, adds the nullable
`posts.facebook_page_id` target with a composite owner/Page foreign key, and
creates short-lived OAuth state and pending-token tables. It also adds a
composite uniqueness constraint to backend sessions so the OAuth state
foreign key binds a session to its internal user in PostgreSQL. The
authenticated connection APIs are implemented separately from Facebook
identity login.

The migration does not assign a Page to any existing post, update or delete
existing records or implement publishing changes. Legacy posts keep a `NULL`
Facebook Page target until their owner explicitly assigns one.
Disconnecting a Page is designed to retain its database row for historical
post references while clearing its encrypted token and marking it inactive.

OAuth connection state is stored as a hash, can be consumed only once, and is
bound to the authenticated internal user and the matching server-side backend
session. The initial connection flow must require a backend cookie session;
bearer-only authentication does not provide a backend session ID to bind to.
Pending user access tokens must be AES-GCM encrypted with associated data
bound to the flow, user, and session, and removed after selection or expiry.
The Facebook credential encryption key is also used for these pending tokens
with a separate purpose-specific associated-data domain.
`cleanup_facebook_connection_flows` removes expired pending flows and flows
whose backend session has expired or been revoked; deleting a state cascades
to its pending token. Cleanup runs opportunistically during connection-flow
operations; deployments should also schedule periodic cleanup if abandoned
flow records need more prompt removal.

The connection API is:

- `POST /integrations/facebook/connect` starts a browser OAuth flow and
  requires an authenticated backend cookie session with CSRF validation. It
  returns only the same-origin continuation path
  `/integrations/facebook/continue`; it does not return OAuth state or the
  Meta authorization URL.
- `GET /integrations/facebook/continue` validates the backend session, the
  HttpOnly flow cookie, and the matching unused/unexpired database state before
  redirecting the browser to Meta.
- `GET /integrations/facebook/callback` verifies the separate flow cookie,
  atomically consumes and commits state before exchanging the code, then
  encrypts the short-lived user token as pending state.
- `GET /integrations/facebook/pages/available` lists only Pages the user can
  publish to.
- `POST /integrations/facebook/pages/diagnostics` temporarily reports only
  granted/declined permission statuses and aggregate Page/task counts. It
  requires the same authenticated session and pending flow cookie and is
  disabled unless `FACEBOOK_PAGE_CONNECTION_DIAGNOSTICS_ENABLED=true`.
- `POST /integrations/facebook/connections` accepts selected Page IDs,
  consumes the pending token once, re-fetches authorized Pages server-side,
  and encrypts the selected Page tokens.
- `GET /integrations/facebook/connections` lists the caller's active
  connections without returning tokens.
- `DELETE /integrations/facebook/connections/{page_id}` deactivates the
  caller's connection and clears its encrypted token while preserving
  historical post references.

Configure `FACEBOOK_PAGE_CONNECTION_REDIRECT_URI` as the exact HTTPS callback
registered in Meta Developer settings. Page connection defaults to requesting
`pages_show_list`, `pages_read_engagement`, and `pages_manage_posts`. If using
Facebook Login for Business, configure a distinct
`FACEBOOK_PAGE_CONNECTION_LOGIN_CONFIG_ID` with the equivalent approved
permissions; it is intentionally separate from `FACEBOOK_LOGIN_CONFIG_ID`.
Page listing additionally checks for the `CREATE_CONTENT` or `MANAGE` Page
task before returning a Page as selectable. Meta App Review and Business
verification requirements depend on the app's deployment and user audience.
Provision `FACEBOOK_PAGE_TOKEN_ENCRYPTION_KEY` before allowing connection
storage. The callback removes its query string from the ASGI request scope
before returning; configure reverse-proxy and load-balancer access logs to omit
OAuth callback query strings as well.

To test the browser flow from Swagger, open `/docs` on the same HTTPS origin as
the API while signed in. Execute `POST /integrations/facebook/connect`; the
Swagger interceptor adds the session's CSRF header and the response sets the
short-lived HttpOnly flow cookie. Open the returned relative continuation URL
in the same browser session as a top-level navigation (for example, in the same
tab). The GET validates the cookie and redirects to Meta without exposing state
in the Swagger JSON response. Complete authorization and return to the callback
in that browser; then use `/integrations/facebook/pages/available` and
`POST /integrations/facebook/connections` to select Pages. Do not copy or log
the Meta redirect URL, callback code, or state.

For temporary Page diagnostics, enable
`FACEBOOK_PAGE_CONNECTION_DIAGNOSTICS_ENABLED=true` only in the backend
process environment and restart the service; do not put the flag in `.env`.
After the OAuth callback returns `authorized: true`, execute
`POST /integrations/facebook/pages/diagnostics` in Swagger in the same HTTPS
origin and browser session. Its response contains only the three permission
statuses and aggregate counts:

```json
{
  "permissions": {
    "pages_show_list": "granted",
    "pages_read_engagement": "declined",
    "pages_manage_posts": "not_returned"
  },
  "total_raw_pages": 4,
  "pages_with_valid_tasks": 3,
  "pages_with_publish_tasks": 1,
  "pages_excluded_by_eligibility": 3
}
```

Valid tasks means a `tasks` array containing only strings. Publish tasks are
`CREATE_CONTENT` or `MANAGE`; excluded is raw Page count minus that eligible
count, including Pages whose tasks were absent or invalid. `not_returned` means
Meta did not return a recognized permission status; it is not interpreted as
`declined`.
After troubleshooting, disable the flag (or remove it from the process
environment) and restart. The temporary endpoint and its diagnostics helper,
tests, and documentation can then be removed; no migration is required.

These APIs do not implement direct Instagram Login or per-user Instagram
credentials. Facebook publishing remains disabled for use until Phase 3C.2
updates the publish, cross-post, retry, and recovery paths to use the explicit
owner-scoped target.

Review and back up the target PostgreSQL database before applying this
migration. Do not apply it until deployment migration status and the target
database have been verified:

```powershell
psql -h localhost -p 5432 -U postgres -d socialmedia -v ON_ERROR_STOP=1 -f migrations/postgres/008_add_facebook_page_connections.sql
```

## Instagram account connection database foundation

`postgres/010_add_instagram_account_connections.sql` additively creates
`instagram_account_credentials` and `instagram_oauth_connection_states`, and
adds the nullable `posts.instagram_account_id` target. Instagram account IDs
are separate from `posts.facebook_page_id`. The owner/account unique
constraint permits one user to connect multiple Instagram accounts, while a
composite post foreign key prevents a post from targeting an account that is
not connected to that post's owner. Legacy posts are not backfilled and keep a
`NULL` Instagram target.

Instagram credentials use a separate AES-GCM key and associated-data domain
from Facebook Page credentials. Provision
`INSTAGRAM_ACCOUNT_TOKEN_ENCRYPTION_KEY` through the deployment secret manager
as a base64-encoded 32-byte key before implementing account connection. Keep
the key separate from Facebook credential and backend session keys; never put
its value in source control or logs. Disconnection is a soft transition that
clears the encrypted token and expiry while retaining the account row for
referential integrity with existing posts.

OAuth state records contain only a SHA-256 state hash and are bound by
composite foreign key to the authenticated internal user and matching backend
session. They expire and support single-use consumption. This migration does
not add a pending-token table.

This migration must only be considered after verifying that migrations 005
through 009 are applied to the intended PostgreSQL database. Back up the
database, confirm the backup is restorable, review the target schema, and test
the migration on a non-production copy before an approved deployment. This
phase does not apply the migration. When deployment is explicitly approved,
the command is:

```powershell
psql -h localhost -p 5432 -U postgres -d socialmedia -v ON_ERROR_STOP=1 -f migrations/postgres/010_add_instagram_account_connections.sql
```

## Instagram Unified Login business connection database foundation

`postgres/011_add_instagram_business_connections.sql` adds the
owner-scoped `instagram_business_connections` parent, which stores one
AES-GCM-encrypted system-user token per owner, client business ID, and
configuration ID. It supports explicit `never` and `finite` expiry modes;
unknown expiry must not be stored as non-expiring. Verified grants are recorded
separately from requested permissions in
`instagram_business_connection_permissions`.

The migration adds a nullable owner-bound business-connection reference to
`instagram_account_credentials`. Unified Login account rows refer to their
shared parent token rather than storing a copy. Existing per-account
credentials and the posts-to-account foreign key are retained. The migration
backfills a disconnection timestamp for already-inactive credential rows so a
later reconnect will not silently reactivate them. It does not alter Facebook
tables or records.

Migration 011 is created but has not been applied to any database. It must
first be tested against a disposable PostgreSQL database using the opt-in
`test_instagram_business_postgres.py` tests. Do not run it against the
application database without a separate backup, review, and explicit approval.

## Facebook video jobs and owned media foundation

`postgres/009_add_facebook_video_jobs_and_media_assets.sql` adds the nullable
`posts.facebook_video_id` and `posts.media_asset_id` columns without changing
legacy post values. It creates owner-scoped `media_assets` records containing
an opaque storage key, media/MIME types, file size, lowercase SHA-256 digest,
and creation time. The composite post-to-asset foreign key checks the internal
owner and media type together. No media ownership or video ID is backfilled.

The migration also creates one durable `facebook_video_jobs` row per post.
Its composite foreign key freezes the owner, selected Facebook Page, media
asset, platform, and media type to the matching post. PostgreSQL triggers
enforce initial state, strict state/phase progression, immutable job bindings,
immutable media identity, and immutable persisted video IDs. Job rows cannot
be deleted or reopened from terminal states. Every worker mutation must be a
conditional update matching `post_id`, `worker_lease_owner`, the expected
`lease_generation`, and `worker_lease_expires_at > CURRENT_TIMESTAMP`; a zero
row count means the worker lost its lease and must stop. Lease generation is a
fencing token, not a substitute for these predicates.

Immediately before sending a publish request, the worker must persist
`external_request_started_at`. If a worker later finds that timestamp but no
persisted video ID, it must mark the job `reconciliation_required` and must
not submit again. This includes the conservative case where the worker crashed
after writing the timestamp but before actually sending the request. A known
video ID may be polled after a restart; the publish request itself is never
automatically retried after an ambiguous outcome.

After Meta returns a video ID, the worker must persist that ID and its job
progress in one transaction using the same lease-owner, generation, and
unexpired-lease predicates. It must abort if any fenced update affects zero
rows. A job may be marked `published` only after the worker has independently
verified a successful published outcome from Meta, not merely after upload
acceptance or receipt of a video ID. The transaction must set
`meta_publish_verified_at` from that verified outcome; database constraints
reject a published job without this marker and the trigger makes it immutable.
The database treats this timestamp as a trusted worker attestation; it cannot
independently verify Meta's response.

Any future operator reconciliation must be a separately reviewed, audited
mechanism. It should record the operator, evidence, decision, and timestamp in
append-only audit data, and may resolve an ambiguous job only to a verified
published or confirmed-failed outcome. It must not move an ambiguous job back
to `queued` or repeat the external publishing request. Marking a job published
through reconciliation requires the same verified-outcome evidence and
`meta_publish_verified_at` marker.

This migration does not implement upload ownership registration, a worker, or
publishing APIs. Application changes must create a `MediaAsset` for new
uploads, compute its SHA-256 digest while streaming, require an owner-matching
asset ID when associating managed media with a post, and revalidate the
association before publishing. The nullable asset association deliberately
preserves legacy posts, but application code must not treat an unowned legacy
URL as proof of upload ownership. Existing photo publishing remains unchanged.
The read-only Facebook video verifier treats the direct Video node status as
advisory: the official [Video reference](https://developers.facebook.com/docs/graph-api/reference/video/)
does not document the requested `status` or `permalink_url` fields, and the
[Page Videos edge](https://developers.facebook.com/docs/graph-api/reference/page/videos/)
does not support reading that edge. Publication therefore requires matching
published-Page-Feed evidence from
[`/{page-id}/feed`](https://developers.facebook.com/docs/graph-api/reference/page/feed/),
including the owner Page, published flag, video attachment target, post ID,
and permalink. Feed reads require `pages_read_engagement` and
`pages_read_user_content`. When using a Login Configuration ID, configure the
new permission there; existing stored Page credentials are not assumed to
contain it and must be reauthorized before that permission is available.

The worker and real Meta submission/polling switches remain disabled by
default. Do not enable them until the required Page permission, deployed
credentials, isolated PostgreSQL trigger tests, and operational reconciliation
process have been reviewed.

The migration preconditions verify the relevant column types, exact owner/Page
unique and foreign-key definitions from migrations 007 and 008, and the
single-column partial Facebook post-ID unique index from migration 002. They
also reject pre-existing Phase 3C.3.1 objects to avoid silently accepting
schema drift. Back up and review the target PostgreSQL schema before applying
it. It has not been applied:

```powershell
psql -h localhost -p 5432 -U postgres -d socialmedia -v ON_ERROR_STOP=1 -f migrations/postgres/009_add_facebook_video_jobs_and_media_assets.sql
```

Rollback is lossless only before the new asset or job tables contain data.
After use, dropping these objects would discard ownership evidence, job audit
state, and video IDs. Do not apply a destructive rollback without first
preserving and reviewing that data. PostgreSQL trigger tests are opt-in: set
`RUN_FACEBOOK_VIDEO_POSTGRES_TRIGGER_TESTS=1` and configure
`FACEBOOK_VIDEO_TEST_DATABASE_URL` to use the `postgresql+psycopg` driver, a
loopback IP address, and the exact disposable database name
`facebook_video_trigger_test`. The tests create and remove only a randomly
named schema within that database. Never point the URL at an application or
shared database.
