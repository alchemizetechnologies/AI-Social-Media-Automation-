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

## Facebook Page publishing

`postgres/002_add_facebook_publishing.sql` adds nullable Facebook post ID,
permalink, and publish-attempt fields to `public.posts`, plus a partial unique
index for non-NULL Facebook post IDs. It does not update, delete, or recreate
existing rows. Back up the target PostgreSQL database before applying it. This
migration has not been run as part of implementation.

Set `FACEBOOK_PAGE_ID`, `FACEBOOK_PAGE_ACCESS_TOKEN`,
`FACEBOOK_GRAPH_API_VERSION=v27.0`, and `FACEBOOK_PUBLISH_API_KEY` in the
project's `.env`. The Page access token is read from `.env` only and is never
returned in API responses. The separate publish key is sent as the
`X-Facebook-Publish-Key` header.

The endpoint is `POST /posts/{post_id}/publish/facebook`. It accepts only a
pending Facebook post with a public HTTPS image URL. A timeout or uncertain
result blocks retries for operator review; a saved Facebook post ID is not
republished if permalink retrieval or persistence fails.

Apply the migration only after reviewing and backing up the target database:

```powershell
psql -h localhost -p 5432 -U postgres -d socialmedia -v ON_ERROR_STOP=1 -f migrations/postgres/002_add_facebook_publishing.sql
```

## Graph API version

Set `INSTAGRAM_GRAPH_API_VERSION=v27.0` in `.env`. The application rejects
missing or unsupported versions instead of making unversioned requests.
`v27.0` is the latest version listed in Meta's
[Graph API changelog](https://developers.facebook.com/documentation/development/graph-api/changelog/)
as of November 25, 2026.

The Instagram publisher uses Meta's API with Unified Login: its host is
`graph.facebook.com`, its credential is a Business Integration System User
access token, and the path uses the shared Instagram professional account ID.
The configuration must grant `instagram_basic` and
`instagram_content_publish`. Do not substitute an Instagram Login token, which
uses `graph.instagram.com` and different permission names.

If publishing fails after a container ID is saved but before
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
legacy `image_url` column and all existing publishing markers. Existing image
URLs are copied into the new `media_url` column, and existing rows receive
`media_type='image'`; user identity, creation time, publication time, and
per-platform statuses remain `NULL` when they cannot be reliably inferred.
The migration does not reset post statuses or publishing timestamps.
Legacy rows without verified `user_id` values are intentionally excluded from
user-scoped reads and cannot be published through authenticated routes until
an operator safely attributes them.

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
`FACEBOOK_APP_SECRET`, `FACEBOOK_OAUTH_REDIRECT_URI`, and a random
`BACKEND_SESSION_SIGNING_KEY` of at least 32 bytes. The redirect URI must be
the exact HTTPS callback registered in Meta Developer settings; the Meta app
must request the `public_profile` permission.

After a successful callback, the backend issues a one-hour, signed,
HttpOnly/Secure session cookie and a CSRF token cookie. State-changing
requests authenticated by the session must send the CSRF cookie value in the
`X-CSRF-Token` header. The session ID is also tracked server-side so logout
revokes it immediately. Apply
`postgres/004_add_backend_sessions.sql` before deploying this session change:

```powershell
psql -h localhost -p 5432 -U postgres -d socialmedia -v ON_ERROR_STOP=1 -f migrations/postgres/004_add_backend_sessions.sql
```

The Meta access token is used only to fetch the verified profile and is not
stored. The temporary Facebook user ID is namespaced by the Meta app ID;
mapping identities to internal user records is a later migration. OIDC Bearer
authentication remains enabled. Never send Meta, Page, or Instagram access
tokens from a client to this backend or place them in query strings or logs.
Outbound Graph API calls use the access token only in the Authorization header.

## Internal identity foundation

`postgres/005_add_internal_identity_foundation.sql` adds the `users` and
`user_identities` tables, plus nullable `posts.owner_user_id` and
`backend_sessions.internal_user_id` foreign keys to `users.id`. Identity
uniqueness is scoped by provider, authority (such as an OIDC issuer or
Facebook app context), and provider subject. It preserves the existing `user_id`
columns and does not assign owners to any existing posts or sessions. The
migration does not alter publishing fields or publishing state. Authentication
and route behavior are not changed by this database/model foundation step.
User and identity IDs are UUIDv4 strings generated by the application; the
migration intentionally defines no database-side UUID default, so direct SQL
inserts into either table must provide an ID. The `created_at` columns have a
`CURRENT_TIMESTAMP` server default.

The migration has not been applied. Review and back up the target PostgreSQL
database before applying it:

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
sets `user_id` from the verified `sub` claim and `user_name` from the signed
name claim. `GET /posts`, `/posts/history`, `/posts/{post_id}`, and
`/posts/user/{user_id}` are scoped to the authenticated user. Timestamps for
new posts are stored in UTC and returned as ISO 8601 strings; historical rows
without known timestamps are left `NULL`, not assigned fabricated dates.

Do not pass `.env` tokens or passwords in API bodies, URLs, logs, or support
messages. Instagram/Facebook publishing still requires the existing separate
publishing keys in addition to the OIDC Bearer token.

## Operator-only reconciliation

There is no public recovery endpoint. The local command
`reconcile_instagram.py` requires the separate
`INSTAGRAM_RECONCILIATION_API_KEY` from `.env`, entered through a hidden prompt.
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
python reconcile_instagram.py --post-id 42
python reconcile_instagram.py --post-id 42 --media-id <verified-media-id>
```
