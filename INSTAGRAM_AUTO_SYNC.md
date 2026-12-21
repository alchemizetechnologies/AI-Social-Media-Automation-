# Instagram to Facebook auto sync

Sync is off by default. This worker imports eligible Instagram media and creates one
Facebook destination per item. Only the existing publishing scheduler and Facebook
workers submit to Meta. Never run a second scheduler for auto sync.

## Consent and native sharing

Before opting in, turn off automatic sharing to Facebook for posts and Reels in
Instagram's Accounts Center. Leave the per-post Facebook sharing switch off too.
The backend cannot independently inspect that setting or reliably identify copies
published by another app. Leaving either sharing path on can create duplicates.
The enable endpoint requires explicit confirmation for each activation.

1. Save one connected account and Page with PUT /instagram/auto-sync/settings.
2. POST /instagram/auto-sync/enable with JSON `{"native_sharing_disabled":true}`.
3. Inspect GET /instagram/auto-sync/history for import and Facebook destination
   outcomes. A reconciliation_required result needs verification before any retry.
4. POST /instagram/auto-sync/disable before changing the pairing or restoring native
   sharing. Disabling prevents new attempts. It cannot recall a request that has
   already passed its durable submission marker. Verification can still finish.

Only new eligible media after activation is considered. Posts made by another
application can also appear. Known backend media IDs are excluded. Prior items
and their uniqueness bindings survive disable and re-enable.

## Deployment prerequisites

Validate and deploy the complete schema through migration 015 before enabling.
The API, sync worker, scheduler, and Facebook Reels worker must all use the updated
code and the same INSTAGRAM_AUTO_SYNC_ENABLED=1 setting. Environment changes in
one shell do not update running processes. Keep the existing scheduler,
Facebook video and Reels flags enabled for the required destinations. The media
directory, public media configuration, credential keys and FFmpeg tools must be
available to the appropriate processes.

The worker resolves `ffmpeg` and `ffprobe` from `PATH`. Set
`INSTAGRAM_AUTO_SYNC_FFMPEG_PATH` and `INSTAGRAM_AUTO_SYNC_FFPROBE_PATH` to absolute
executable paths when they are installed elsewhere. Incompatible but decodable
videos are normalized before import; Reel output uses padded 1080x1920 H.264 at
30 fps and AAC LC stereo when audio exists. Missing tools are retried as an
operational error, while unsupported or undecodable media is skipped.

When approved for live use, launch the sync worker in its own PowerShell session
from the project root with the shared feature flag already enabled.

```powershell
.\.venv\Scripts\python.exe -m instagram_auto_sync_worker
```

INSTAGRAM_AUTO_SYNC_POLL_SECONDS defaults to 300 (30–86400). The worker staggers
first polls over 1–15 seconds. INSTAGRAM_AUTO_SYNC_BATCH_SIZE defaults to 10
(1–100 owners per pass). Each selected owner gets at most one bounded scan, one
import and one handoff per pass. Discovery and download use expiring leases.
Handoff uses a short database transaction with a unique source key and group
link. No signed download URLs or credentials are stored in publishing history.
