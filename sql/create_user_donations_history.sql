-- ================================================================
-- Think.4U — User donations history (payments) table
-- ================================================================
-- Run this once in the Neon SQL Editor.
-- It creates the donations table used by the user dashboard.
-- It is safe to run more than once.
-- For a brand new Neon database, run sql/neon_schema.sql first.
-- ================================================================

BEGIN;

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
    payment_method TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    failure_reason TEXT,
    gateway_response JSONB,
    paid_at TIMESTAMPTZ,
    failed_at TIMESTAMPTZ,
    receipt_emailed BOOLEAN NOT NULL DEFAULT false,
    verified_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Add columns if the table already existed with fewer columns.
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
ALTER TABLE public.donations ADD COLUMN IF NOT EXISTS payment_method TEXT;
ALTER TABLE public.donations ADD COLUMN IF NOT EXISTS status TEXT NOT NULL DEFAULT 'pending';
ALTER TABLE public.donations ADD COLUMN IF NOT EXISTS failure_reason TEXT;
ALTER TABLE public.donations ADD COLUMN IF NOT EXISTS gateway_response JSONB;
ALTER TABLE public.donations ADD COLUMN IF NOT EXISTS paid_at TIMESTAMPTZ;
ALTER TABLE public.donations ADD COLUMN IF NOT EXISTS failed_at TIMESTAMPTZ;
ALTER TABLE public.donations ADD COLUMN IF NOT EXISTS receipt_emailed BOOLEAN NOT NULL DEFAULT false;
ALTER TABLE public.donations ADD COLUMN IF NOT EXISTS verified_at TIMESTAMPTZ;
ALTER TABLE public.donations ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ NOT NULL DEFAULT NOW();
ALTER TABLE public.donations ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW();

-- Link each donation to a user account when the users table exists.
DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM information_schema.tables
        WHERE table_schema = 'public' AND table_name = 'users'
    ) AND NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'donations_user_id_fkey'
    ) THEN
        ALTER TABLE public.donations
            ADD CONSTRAINT donations_user_id_fkey
            FOREIGN KEY (user_id) REFERENCES public.users(id) ON DELETE SET NULL;
    END IF;
END $$;

-- Indexes for fast per-user payment history.
CREATE UNIQUE INDEX IF NOT EXISTS idx_donations_uuid ON public.donations(uuid);
CREATE UNIQUE INDEX IF NOT EXISTS idx_donations_ref_unique ON public.donations(donation_ref) WHERE donation_ref IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_donations_number ON public.donations(donation_number);
CREATE INDEX IF NOT EXISTS idx_donations_user_id ON public.donations(user_id);
CREATE INDEX IF NOT EXISTS idx_donations_user_created ON public.donations(user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_donations_email ON public.donations(email);
CREATE INDEX IF NOT EXISTS idx_donations_email_created ON public.donations(email, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_donations_status ON public.donations(status);
CREATE INDEX IF NOT EXISTS idx_donations_purpose ON public.donations(purpose_type, purpose_id);
CREATE INDEX IF NOT EXISTS idx_donations_created_at ON public.donations(created_at DESC);

-- Keep updated_at current.
CREATE OR REPLACE FUNCTION public.set_updated_at()
RETURNS TRIGGER AS $$
BEGIN
    NEW.updated_at = NOW();
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_donations_updated_at ON public.donations;
CREATE TRIGGER trg_donations_updated_at
BEFORE UPDATE ON public.donations
FOR EACH ROW EXECUTE FUNCTION public.set_updated_at();

-- Allow the Flask backend role to read and write donation records.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'neondb_owner') THEN
        EXECUTE 'ALTER TABLE public.donations ENABLE ROW LEVEL SECURITY';
        EXECUTE 'ALTER TABLE public.donations FORCE ROW LEVEL SECURITY';
        IF NOT EXISTS (
            SELECT 1 FROM pg_policies
            WHERE schemaname = 'public' AND tablename = 'donations'
            AND policyname = 'think4u_donations_app'
        ) THEN
            EXECUTE 'CREATE POLICY think4u_donations_app ON public.donations FOR ALL TO neondb_owner USING (true) WITH CHECK (true)';
        END IF;
    END IF;
END $$;

COMMIT;
