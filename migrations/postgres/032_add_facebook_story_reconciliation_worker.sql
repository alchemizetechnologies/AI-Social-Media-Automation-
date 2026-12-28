ALTER TABLE public.publishing_destinations
  ADD COLUMN IF NOT EXISTS reconciliation_next_check_at TIMESTAMPTZ,
  ADD COLUMN IF NOT EXISTS reconciliation_attempt_count INTEGER NOT NULL DEFAULT 0,
  ADD COLUMN IF NOT EXISTS reconciliation_deadline_at TIMESTAMPTZ,
  ADD COLUMN IF NOT EXISTS reconciliation_lease_generation INTEGER NOT NULL DEFAULT 0;
CREATE INDEX IF NOT EXISTS ix_story_reconciliation_due
  ON public.publishing_destinations (reconciliation_next_check_at, id)
  WHERE story_status = 'reconciliation_required';
