-- =============================================================================
-- Think.4U — Cashfree Donation Payment Lifecycle Migration
-- =============================================================================
-- Safe, idempotent, non-destructive PostgreSQL migration for Neon DB.
-- Can be run repeatedly without dropping tables, deleting rows, or
-- overwriting existing user/donation data.
--
-- Tables covered:
--   1. public.donations          (existing table, columns/indexes ensured)
--   2. public.payment_attempts   (new: multiple attempts per donation/order)
--   3. public.webhook_events     (new: idempotent webhook audit & dedup log)
-- =============================================================================

BEGIN;

CREATE EXTENSION IF NOT EXISTS pgcrypto;

-- -----------------------------------------------------------------------------
-- 1) Shared updated_at trigger helper
-- -----------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION public.set_updated_at()
RETURNS TRIGGER AS $$
BEGIN
    NEW.updated_at = NOW();
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

-- -----------------------------------------------------------------------------
-- 2) public.donations (reuse existing table, add missing columns safely)
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS public.donations (
    id BIGSERIAL PRIMARY KEY,
    uuid UUID NOT NULL DEFAULT gen_random_uuid(),
    user_id BIGINT,
    name TEXT,
    email TEXT,
    phone TEXT,
    address TEXT,
    amount INTEGER NOT NULL CHECK (amount > 0),
    currency TEXT NOT NULL DEFAULT 'INR',
    donation_ref TEXT,
    donation_number BIGINT,
    purpose_type TEXT NOT NULL DEFAULT 'self',
    purpose_id TEXT,
    purpose_label TEXT,
    razorpay_order_id TEXT UNIQUE,
    razorpay_payment_id TEXT,
    razorpay_signature TEXT,
    cf_order_id TEXT,
    cf_payment_id TEXT,
    payment_session_id TEXT,
    payment_method TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    failure_reason TEXT,
    gateway_response JSONB,
    paid_at TIMESTAMPTZ,
    failed_at TIMESTAMPTZ,
    abandoned_at TIMESTAMPTZ,
    receipt_emailed BOOLEAN NOT NULL DEFAULT false,
    verified_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

ALTER TABLE public.donations ADD COLUMN IF NOT EXISTS uuid UUID NOT NULL DEFAULT gen_random_uuid();
ALTER TABLE public.donations ADD COLUMN IF NOT EXISTS user_id BIGINT;
ALTER TABLE public.donations ADD COLUMN IF NOT EXISTS name TEXT;
ALTER TABLE public.donations ADD COLUMN IF NOT EXISTS email TEXT;
ALTER TABLE public.donations ADD COLUMN IF NOT EXISTS phone TEXT;
ALTER TABLE public.donations ADD COLUMN IF NOT EXISTS address TEXT;
ALTER TABLE public.donations ADD COLUMN IF NOT EXISTS currency TEXT NOT NULL DEFAULT 'INR';
ALTER TABLE public.donations ADD COLUMN IF NOT EXISTS donation_ref TEXT;
ALTER TABLE public.donations ADD COLUMN IF NOT EXISTS donation_number BIGINT;
ALTER TABLE public.donations ADD COLUMN IF NOT EXISTS purpose_type TEXT NOT NULL DEFAULT 'self';
ALTER TABLE public.donations ADD COLUMN IF NOT EXISTS purpose_id TEXT;
ALTER TABLE public.donations ADD COLUMN IF NOT EXISTS purpose_label TEXT;
ALTER TABLE public.donations ADD COLUMN IF NOT EXISTS razorpay_order_id TEXT;
ALTER TABLE public.donations ADD COLUMN IF NOT EXISTS razorpay_payment_id TEXT;
ALTER TABLE public.donations ADD COLUMN IF NOT EXISTS razorpay_signature TEXT;
ALTER TABLE public.donations ADD COLUMN IF NOT EXISTS cf_order_id TEXT;
ALTER TABLE public.donations ADD COLUMN IF NOT EXISTS cf_payment_id TEXT;
ALTER TABLE public.donations ADD COLUMN IF NOT EXISTS payment_session_id TEXT;
ALTER TABLE public.donations ADD COLUMN IF NOT EXISTS payment_method TEXT;
ALTER TABLE public.donations ADD COLUMN IF NOT EXISTS status TEXT NOT NULL DEFAULT 'pending';
ALTER TABLE public.donations ADD COLUMN IF NOT EXISTS failure_reason TEXT;
ALTER TABLE public.donations ADD COLUMN IF NOT EXISTS gateway_response JSONB;
ALTER TABLE public.donations ADD COLUMN IF NOT EXISTS paid_at TIMESTAMPTZ;
ALTER TABLE public.donations ADD COLUMN IF NOT EXISTS failed_at TIMESTAMPTZ;
ALTER TABLE public.donations ADD COLUMN IF NOT EXISTS abandoned_at TIMESTAMPTZ;
ALTER TABLE public.donations ADD COLUMN IF NOT EXISTS receipt_emailed BOOLEAN NOT NULL DEFAULT false;
ALTER TABLE public.donations ADD COLUMN IF NOT EXISTS verified_at TIMESTAMPTZ;
ALTER TABLE public.donations ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ NOT NULL DEFAULT NOW();
ALTER TABLE public.donations ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW();

-- Backfill cf_order_id / cf_payment_id from legacy razorpay_* columns for Cashfree rows
UPDATE public.donations
SET cf_order_id = razorpay_order_id
WHERE cf_order_id IS NULL
  AND razorpay_order_id IS NOT NULL
  AND UPPER(razorpay_order_id) LIKE 'CF_%';

UPDATE public.donations
SET cf_payment_id = razorpay_payment_id
WHERE cf_payment_id IS NULL
  AND razorpay_payment_id IS NOT NULL
  AND razorpay_payment_id <> ''
  AND UPPER(COALESCE(razorpay_order_id, '')) LIKE 'CF_%';

-- Foreign key to public.users when public.users exists
DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM information_schema.tables
        WHERE table_schema = 'public' AND table_name = 'users'
    ) AND NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'donations_user_id_fkey'
          AND conrelid = 'public.donations'::regclass
          AND contype = 'f'
    ) THEN
        ALTER TABLE public.donations
            ADD CONSTRAINT donations_user_id_fkey
            FOREIGN KEY (user_id) REFERENCES public.users(id) ON DELETE SET NULL;
    END IF;
END $$;

-- Indexes for public.donations
CREATE UNIQUE INDEX IF NOT EXISTS idx_donations_uuid ON public.donations(uuid);
CREATE UNIQUE INDEX IF NOT EXISTS idx_donations_ref_unique ON public.donations(donation_ref) WHERE donation_ref IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS idx_donations_cf_order_id_unique ON public.donations(cf_order_id) WHERE cf_order_id IS NOT NULL AND cf_order_id <> '';
CREATE INDEX IF NOT EXISTS idx_donations_order_id ON public.donations(razorpay_order_id);
CREATE INDEX IF NOT EXISTS idx_donations_number ON public.donations(donation_number);
CREATE INDEX IF NOT EXISTS idx_donations_user_id ON public.donations(user_id);
CREATE INDEX IF NOT EXISTS idx_donations_user_created ON public.donations(user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_donations_email ON public.donations(email);
CREATE INDEX IF NOT EXISTS idx_donations_email_created ON public.donations(email, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_donations_status ON public.donations(status);
CREATE INDEX IF NOT EXISTS idx_donations_purpose ON public.donations(purpose_type, purpose_id);
CREATE INDEX IF NOT EXISTS idx_donations_created_at ON public.donations(created_at DESC);

DROP TRIGGER IF EXISTS trg_donations_updated_at ON public.donations;
CREATE TRIGGER trg_donations_updated_at
BEFORE UPDATE ON public.donations
FOR EACH ROW EXECUTE FUNCTION public.set_updated_at();

-- -----------------------------------------------------------------------------
-- 3) public.payment_attempts (preserves every payment attempt per order)
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS public.payment_attempts (
    id BIGSERIAL PRIMARY KEY,
    uuid UUID NOT NULL DEFAULT gen_random_uuid(),
    donation_id BIGINT REFERENCES public.donations(id) ON DELETE CASCADE,
    gateway TEXT NOT NULL DEFAULT 'cashfree',
    order_id TEXT NOT NULL,
    cf_payment_id TEXT,
    payment_status TEXT NOT NULL DEFAULT 'PENDING',
    payment_amount_paise INTEGER,
    payment_currency TEXT NOT NULL DEFAULT 'INR',
    payment_method TEXT,
    payment_group TEXT,
    payment_message TEXT,
    bank_reference TEXT,
    payment_time TIMESTAMPTZ,
    gateway_response JSONB,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_payment_attempts_order_cf_pay
    ON public.payment_attempts(order_id, cf_payment_id)
    WHERE cf_payment_id IS NOT NULL AND cf_payment_id <> '';
CREATE INDEX IF NOT EXISTS idx_payment_attempts_donation_id ON public.payment_attempts(donation_id);
CREATE INDEX IF NOT EXISTS idx_payment_attempts_order_id ON public.payment_attempts(order_id);
CREATE INDEX IF NOT EXISTS idx_payment_attempts_cf_payment_id ON public.payment_attempts(cf_payment_id);
CREATE INDEX IF NOT EXISTS idx_payment_attempts_status ON public.payment_attempts(payment_status);

DROP TRIGGER IF EXISTS trg_payment_attempts_updated_at ON public.payment_attempts;
CREATE TRIGGER trg_payment_attempts_updated_at
BEFORE UPDATE ON public.payment_attempts
FOR EACH ROW EXECUTE FUNCTION public.set_updated_at();

-- -----------------------------------------------------------------------------
-- 4) public.webhook_events (idempotent webhook log & HEALTH_ALERT audit)
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS public.webhook_events (
    id BIGSERIAL PRIMARY KEY,
    uuid UUID NOT NULL DEFAULT gen_random_uuid(),
    gateway TEXT NOT NULL DEFAULT 'cashfree',
    event_type TEXT NOT NULL,
    idempotency_key TEXT,
    webhook_version TEXT,
    webhook_attempt INTEGER,
    order_id TEXT,
    cf_payment_id TEXT,
    donation_id BIGINT REFERENCES public.donations(id) ON DELETE SET NULL,
    event_time TIMESTAMPTZ,
    processing_status TEXT NOT NULL DEFAULT 'received',
    processing_error TEXT,
    payload_summary JSONB,
    received_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    processed_at TIMESTAMPTZ,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_webhook_events_idempotency_unique
    ON public.webhook_events(idempotency_key)
    WHERE idempotency_key IS NOT NULL AND idempotency_key <> '';
CREATE INDEX IF NOT EXISTS idx_webhook_events_event_type ON public.webhook_events(event_type);
CREATE INDEX IF NOT EXISTS idx_webhook_events_order_id ON public.webhook_events(order_id);
CREATE INDEX IF NOT EXISTS idx_webhook_events_cf_payment_id ON public.webhook_events(cf_payment_id);
CREATE INDEX IF NOT EXISTS idx_webhook_events_processing_status ON public.webhook_events(processing_status);
CREATE INDEX IF NOT EXISTS idx_webhook_events_received_at ON public.webhook_events(received_at DESC);

DROP TRIGGER IF EXISTS trg_webhook_events_updated_at ON public.webhook_events;
CREATE TRIGGER trg_webhook_events_updated_at
BEFORE UPDATE ON public.webhook_events
FOR EACH ROW EXECUTE FUNCTION public.set_updated_at();

-- -----------------------------------------------------------------------------
-- 5) Row Level Security policies (matching sql/neon_rls.sql)
-- -----------------------------------------------------------------------------
DO $$
DECLARE
    tbl TEXT;
    pol_name TEXT;
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'neondb_owner') THEN
        FOREACH tbl IN ARRAY ARRAY['donations', 'payment_attempts', 'webhook_events'] LOOP
            pol_name := 'think4u_' || tbl || '_app';
            EXECUTE format('ALTER TABLE public.%I ENABLE ROW LEVEL SECURITY', tbl);
            EXECUTE format('ALTER TABLE public.%I FORCE ROW LEVEL SECURITY', tbl);
            IF NOT EXISTS (
                SELECT 1 FROM pg_policies
                WHERE schemaname = 'public' AND tablename = tbl AND policyname = pol_name
            ) THEN
                EXECUTE format(
                    'CREATE POLICY %I ON public.%I FOR ALL TO neondb_owner USING (true) WITH CHECK (true)',
                    pol_name, tbl
                );
            END IF;
        END LOOP;
    END IF;
END $$;

COMMIT;
