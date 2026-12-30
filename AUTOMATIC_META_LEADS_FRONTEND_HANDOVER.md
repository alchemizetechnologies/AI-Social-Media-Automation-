# Automatic Meta Lead Capture

Status: backend implementation prepared and isolated migration/mocked workflow validated; production migration, Meta configuration, Page subscription, workers, and live retrieval are not enabled.

## Webhook contract

- `GET /integrations/meta/leads/webhook`
  - Meta sends `hub.mode=subscribe`, `hub.verify_token`, and `hub.challenge`.
  - The backend returns the challenge only when `META_LEAD_WEBHOOK_VERIFY_TOKEN` matches.
- `POST /integrations/meta/leads/webhook`
  - Send the raw JSON body with `X-Hub-Signature-256: sha256=<HMAC-SHA256>`.
  - The HMAC uses `FACEBOOK_APP_SECRET`. Invalid signatures are rejected with 403.
  - Accepted events are durably recorded and deduplicated; lead details are processed by the controlled processor, not by frontend code.

Focused validation currently passes 7 mocked ingestion tests. The processor is disabled unless `META_LEAD_PROCESSOR_ENABLED=1` is explicitly set in a controlled worker process.

The explicit worker entry point is `META_LEAD_PROCESSOR_ENABLED=1 python scripts/process_meta_leads.py`. It is intentionally not imported or started by the API application. The processor claims rows with database locks and leases; active leases are not concurrently processed, while expired leases are recoverable.

Additional focused checks pass for active/expired lease behavior, Instagram-origin metadata, unknown provider platform handling, and disabled-by-default startup. Real two-session PostgreSQL concurrency validation now passes: one durable event, one successful claim, one already-processed result, and one final Lead. The module is technically validated in isolation; external Meta authorization and production release controls remain required.

## Configuration and operations

Set `FACEBOOK_APP_SECRET`, `META_LEAD_WEBHOOK_VERIFY_TOKEN`, and the existing encrypted Facebook Page credential configuration. Apply migration 038 only through the approved migration process. Do not expose these values in frontend bundles.

Meta must approve/configure the Webhooks product, Page `leadgen` subscription, app installation, lead-retrieval permissions, and Lead Access. Existing publishing authorization is insufficient.

## Stored source fields

The existing Lead record is extended with `meta_lead_id`, `meta_page_id`, `meta_form_id`, `meta_ad_id`, `meta_campaign_id`, and provider source details when Meta supplies them. Missing provider metadata remains null. Internal `campaign_id` is unchanged.

## Frontend behavior

The frontend continues using the existing `/leads` APIs for listing, filtering, notes, status updates, summaries, and CSV export. It does not call Meta or the webhook endpoint. Use the existing session authentication and CSRF contract for state-changing Lead APIs.

## Safety and limitations

Events are owner-resolved by connected Page ID, deduplicated by Page/Meta lead ID, retried with bounded attempts, and moved to `dead_letter` after exhaustion. Tokens and personal data are not written to logs. Facebook and Instagram Lead Ads use the applicable Page leadgen workflow; Instagram/Page association must be configured in Meta. Production readiness remains blocked on migration 038 approval, Meta App Review/Lead Access, Page subscription, and controlled worker approval.
