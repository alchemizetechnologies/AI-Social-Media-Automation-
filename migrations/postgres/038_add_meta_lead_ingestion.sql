BEGIN;
ALTER TABLE public.leads
  ADD COLUMN IF NOT EXISTS meta_lead_id VARCHAR(255),
  ADD COLUMN IF NOT EXISTS meta_page_id VARCHAR(255),
  ADD COLUMN IF NOT EXISTS meta_form_id VARCHAR(255),
  ADD COLUMN IF NOT EXISTS meta_ad_id VARCHAR(255),
  ADD COLUMN IF NOT EXISTS meta_campaign_id VARCHAR(255),
  ADD COLUMN IF NOT EXISTS source_details JSONB;
CREATE UNIQUE INDEX IF NOT EXISTS uq_leads_meta_lead_id ON public.leads(meta_lead_id) WHERE meta_lead_id IS NOT NULL;
CREATE TABLE IF NOT EXISTS public.meta_lead_webhook_events (
 id UUID PRIMARY KEY,
 page_id VARCHAR(255) NOT NULL,
 meta_lead_id VARCHAR(255) NOT NULL,
 event_payload JSONB NOT NULL,
 status VARCHAR(16) NOT NULL DEFAULT 'received' CHECK (status IN ('received','processing','processed','retryable','dead_letter')),
 attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
 last_error VARCHAR(512), lease_owner VARCHAR(128), lease_expires_at TIMESTAMPTZ,
 received_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP, processed_at TIMESTAMPTZ,
 CONSTRAINT uq_meta_lead_events_page_lead UNIQUE(page_id, meta_lead_id)
);
CREATE INDEX IF NOT EXISTS ix_meta_lead_events_status_lease ON public.meta_lead_webhook_events(status, lease_expires_at);
COMMIT;
