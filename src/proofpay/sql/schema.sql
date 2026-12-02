-- ProofPay schema. Safe to run again (IF NOT EXISTS). LangGraph creates its own checkpoint tables.
-- Shape follows the course's prod_schema.sql: CHECK constraints for every status, UNIQUE idempotency keys,
-- partial unique indexes for "at most one live ...", and an audit table with one row per workflow step.

-- ---------------------------------------------------------------------------------------------------
-- Who pays, under which rules, from which budget
-- ---------------------------------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS organizations (
    org_id  TEXT PRIMARY KEY,
    name    TEXT NOT NULL
);

-- Policy limits are versioned: an approval is bound to the version it was made under.
CREATE TABLE IF NOT EXISTS payment_policies (
    policy_version   TEXT PRIMARY KEY,
    org_id           TEXT NOT NULL REFERENCES organizations(org_id),
    auto_limit       NUMERIC(12, 2) NOT NULL CHECK (auto_limit >= 0),    -- above this: a reviewer must approve
    senior_limit     NUMERIC(12, 2) NOT NULL CHECK (senior_limit >= auto_limit), -- above this: a senior reviewer
    daily_limit      NUMERIC(12, 2) NOT NULL CHECK (daily_limit > 0),    -- per worker, per day, all payouts together
    min_confidence   NUMERIC(3, 2)  NOT NULL CHECK (min_confidence BETWEEN 0 AND 1),
    active           BOOLEAN NOT NULL DEFAULT TRUE,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
-- Exactly one active policy per organization.
CREATE UNIQUE INDEX IF NOT EXISTS payment_policies_one_active ON payment_policies (org_id) WHERE active;

CREATE TABLE IF NOT EXISTS budgets (
    budget_id   TEXT PRIMARY KEY,
    org_id      TEXT NOT NULL REFERENCES organizations(org_id),
    name        TEXT NOT NULL,
    total       NUMERIC(12, 2) NOT NULL CHECK (total >= 0),
    reserved    NUMERIC(12, 2) NOT NULL DEFAULT 0 CHECK (reserved >= 0),  -- approved or pending, not yet paid
    spent       NUMERIC(12, 2) NOT NULL DEFAULT 0 CHECK (spent >= 0),     -- confirmed by the provider
    CHECK (reserved + spent <= total)   -- the database itself refuses to overspend
);

-- ---------------------------------------------------------------------------------------------------
-- People
-- ---------------------------------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS workers (
    worker_id                TEXT PRIMARY KEY,
    org_id                   TEXT NOT NULL REFERENCES organizations(org_id),
    name                     TEXT NOT NULL,
    phone                    TEXT NOT NULL,
    payout_phone             TEXT NOT NULL,          -- the beneficiary (M-Pesa style number, fictional)
    payout_phone_changed_at  TIMESTAMPTZ,            -- a recent change triggers a beneficiary check
    fraud_flag               BOOLEAN NOT NULL DEFAULT FALSE,
    active                   BOOLEAN NOT NULL DEFAULT TRUE,
    joined_at                TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS reviewers (
    reviewer_id  TEXT PRIMARY KEY,
    org_id       TEXT NOT NULL REFERENCES organizations(org_id),
    name         TEXT NOT NULL,
    role         TEXT NOT NULL CHECK (role IN ('REVIEWER', 'SENIOR')),
    active       BOOLEAN NOT NULL DEFAULT TRUE
);

-- ---------------------------------------------------------------------------------------------------
-- Work: a task is assigned to one worker; each attempt to complete it is a submission
-- ---------------------------------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS tasks (
    task_id         TEXT PRIMARY KEY,
    org_id          TEXT NOT NULL REFERENCES organizations(org_id),
    budget_id       TEXT NOT NULL REFERENCES budgets(budget_id),
    worker_id       TEXT NOT NULL REFERENCES workers(worker_id),
    task_type       TEXT NOT NULL CHECK (task_type IN ('RETAIL_SURVEY')),   -- one task type for the MVP
    title           TEXT NOT NULL,
    description     TEXT NOT NULL,            -- free text; the requirements agent extracts criteria from it
    agreement_id    TEXT NOT NULL,            -- which contract in the knowledge base applies
    amount          NUMERIC(12, 2) NOT NULL CHECK (amount > 0),
    currency        TEXT NOT NULL DEFAULT 'KES',
    shop_name       TEXT NOT NULL,
    shop_lat        NUMERIC(9, 6) NOT NULL,
    shop_lng        NUMERIC(9, 6) NOT NULL,
    radius_m        INTEGER NOT NULL DEFAULT 150 CHECK (radius_m > 0),   -- GPS must be within this distance
    requirements_changed_at TIMESTAMPTZ,      -- set if the employer edits requirements after assignment
    status          TEXT NOT NULL DEFAULT 'ASSIGNED'
                    CHECK (status IN ('ASSIGNED', 'SUBMITTED', 'NEEDS_CORRECTION', 'UNDER_REVIEW',
                                      'ON_HOLD', 'APPROVED', 'REJECTED', 'PAID', 'DISPUTED')),
    assigned_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    due_at          TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS tasks_worker_idx ON tasks (worker_id);

CREATE TABLE IF NOT EXISTS submissions (
    submission_id    TEXT PRIMARY KEY,
    task_id          TEXT NOT NULL REFERENCES tasks(task_id),
    worker_id        TEXT NOT NULL REFERENCES workers(worker_id),
    attempt          INTEGER NOT NULL DEFAULT 1 CHECK (attempt > 0),
    thread_id        TEXT NOT NULL UNIQUE,     -- the LangGraph thread that processes this submission
    gps_lat          NUMERIC(9, 6),
    gps_lng          NUMERIC(9, 6),
    contact_name     TEXT,
    contact_phone    TEXT,
    questionnaire    JSONB NOT NULL DEFAULT '{}',   -- untrusted worker input
    photo_path       TEXT,                          -- file under evidence/<submission_id>/
    photo_sha256     TEXT,                          -- exact-duplicate detection
    status           TEXT NOT NULL DEFAULT 'RECEIVED'
                     CHECK (status IN ('RECEIVED', 'VERIFYING', 'NEEDS_CORRECTION', 'UNDER_REVIEW',
                                       'ON_HOLD', 'APPROVED', 'REJECTED', 'PAID')),
    submitted_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (task_id, attempt)
);
CREATE INDEX IF NOT EXISTS submissions_photo_idx ON submissions (photo_sha256);
CREATE INDEX IF NOT EXISTS submissions_worker_time_idx ON submissions (worker_id, submitted_at DESC);

-- The structured report from the verification and fraud agents (what the AI recommended, with citations).
CREATE TABLE IF NOT EXISTS verification_reports (
    report_id        BIGSERIAL PRIMARY KEY,
    submission_id    TEXT NOT NULL REFERENCES submissions(submission_id),
    criteria         JSONB NOT NULL,       -- [{criterion, result, evidence, citation}]
    risk_signals     JSONB NOT NULL DEFAULT '[]',
    all_passed       BOOLEAN NOT NULL,
    confidence       NUMERIC(3, 2) NOT NULL CHECK (confidence BETWEEN 0 AND 1),
    recommendation   TEXT NOT NULL CHECK (recommendation IN ('APPROVE', 'CORRECT', 'REVIEW', 'HOLD')),
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- ---------------------------------------------------------------------------------------------------
-- Money: one payout per submission, at most one live payout per task
-- ---------------------------------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS payouts (
    payout_id          BIGSERIAL PRIMARY KEY,
    submission_id      TEXT NOT NULL REFERENCES submissions(submission_id),
    purpose            TEXT NOT NULL DEFAULT 'WORK' CHECK (purpose IN ('WORK', 'DISPUTE')),  -- DISPUTE: after an overturn
    task_id            TEXT NOT NULL REFERENCES tasks(task_id),
    worker_id          TEXT NOT NULL REFERENCES workers(worker_id),
    budget_id          TEXT NOT NULL REFERENCES budgets(budget_id),
    beneficiary_phone  TEXT NOT NULL,           -- copied at creation: a later phone change cannot redirect it
    amount             NUMERIC(12, 2) NOT NULL CHECK (amount > 0),
    currency           TEXT NOT NULL DEFAULT 'KES',
    policy_version     TEXT NOT NULL REFERENCES payment_policies(policy_version),
    approval_level     TEXT NOT NULL CHECK (approval_level IN ('AUTO', 'REVIEWER', 'SENIOR')),
    status             TEXT NOT NULL DEFAULT 'PENDING_APPROVAL'
                       CHECK (status IN ('PENDING_APPROVAL', 'APPROVED', 'REJECTED',
                                         'SENT', 'CONFIRMED', 'FAILED', 'UNKNOWN')),
    idempotency_key    TEXT NOT NULL UNIQUE,    -- sha256(submission | amount | beneficiary | policy_version)
    provider_ref       TEXT,                    -- the provider's id, once it accepted the instruction
    decided_by         TEXT,                    -- reviewer id, or 'system:auto'
    decision_note      TEXT,
    decided_at         TIMESTAMPTZ,
    created_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at         TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
-- Upgrades for databases created before disputes existed (safe to run again).
-- A rejected payout may be followed by a DISPUTE payout for the same submission, so submission_id is no
-- longer unique on its own. The rule that matters stays: a task is paid at most once (index below).
ALTER TABLE payouts ADD COLUMN IF NOT EXISTS purpose TEXT NOT NULL DEFAULT 'WORK'
    CHECK (purpose IN ('WORK', 'DISPUTE'));
ALTER TABLE payouts DROP CONSTRAINT IF EXISTS payouts_submission_id_key;
CREATE INDEX IF NOT EXISTS payouts_submission_idx ON payouts (submission_id);

-- A task is paid at most once, even across resubmissions and disputes: only one payout per task may be live.
CREATE UNIQUE INDEX IF NOT EXISTS payouts_one_live_per_task
    ON payouts (task_id) WHERE status NOT IN ('REJECTED', 'FAILED');
CREATE INDEX IF NOT EXISTS payouts_worker_day_idx ON payouts (worker_id, created_at);

-- ---------------------------------------------------------------------------------------------------
-- The mock payment provider: a separate schema, because it stands in for an external system.
-- It deduplicates by idempotency key the way real providers do, so a retried instruction is never paid twice.
-- Only the provider MCP server writes here.
-- ---------------------------------------------------------------------------------------------------
CREATE SCHEMA IF NOT EXISTS provider;

CREATE TABLE IF NOT EXISTS provider.payout_instructions (
    provider_ref      TEXT PRIMARY KEY,
    idempotency_key   TEXT NOT NULL UNIQUE,
    beneficiary_phone TEXT NOT NULL,
    amount            NUMERIC(12, 2) NOT NULL CHECK (amount > 0),
    currency          TEXT NOT NULL,
    status            TEXT NOT NULL CHECK (status IN ('ACCEPTED', 'COMPLETED', 'FAILED')),
    received_count    INTEGER NOT NULL DEFAULT 1,   -- how many times this key was sent (retries show up here)
    created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Acceptance criteria extracted from a contract, stored once per exact contract text (fingerprint of the
-- retrieved passages). Every submission under the same contract version reuses them. Not demo data, so the
-- seed does not clear it; a changed contract has a new fingerprint and is extracted again.
CREATE TABLE IF NOT EXISTS requirements_cache (
    fingerprint  TEXT PRIMARY KEY,
    task_type    TEXT NOT NULL,
    criteria     JSONB NOT NULL,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- ---------------------------------------------------------------------------------------------------
-- Disputes, notifications and the audit trail
-- ---------------------------------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS disputes (
    dispute_id     BIGSERIAL PRIMARY KEY,
    submission_id  TEXT NOT NULL REFERENCES submissions(submission_id),
    worker_id      TEXT NOT NULL REFERENCES workers(worker_id),
    reason         TEXT NOT NULL,               -- untrusted worker input
    status         TEXT NOT NULL DEFAULT 'OPEN' CHECK (status IN ('OPEN', 'UPHELD', 'OVERTURNED')),
    summary        TEXT,                        -- prepared by the dispute agent for the reviewer
    decided_by     TEXT,
    decided_at     TIMESTAMPTZ,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
ALTER TABLE disputes ADD COLUMN IF NOT EXISTS thread_id TEXT;              -- the dispute's own workflow thread
ALTER TABLE disputes ADD COLUMN IF NOT EXISTS original_payout_id BIGINT;   -- the rejected payout being contested
ALTER TABLE disputes ADD COLUMN IF NOT EXISTS original_reviewer TEXT;      -- may not decide the dispute
ALTER TABLE disputes ADD COLUMN IF NOT EXISTS decision_note TEXT;
-- One open dispute per submission.
CREATE UNIQUE INDEX IF NOT EXISTS disputes_one_open ON disputes (submission_id) WHERE status = 'OPEN';

-- Written by the notifier MCP server instead of sending real email or SMS.
CREATE TABLE IF NOT EXISTS notifications (
    notification_id  BIGSERIAL PRIMARY KEY,
    recipient_type   TEXT NOT NULL CHECK (recipient_type IN ('WORKER', 'REVIEWER')),
    recipient_id     TEXT NOT NULL,
    submission_id    TEXT REFERENCES submissions(submission_id),
    kind             TEXT NOT NULL,             -- e.g. CORRECTION_REQUEST, PAYOUT_SENT, REVIEW_NEEDED
    message          TEXT NOT NULL,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- One row per workflow step. Append-only: the trigger below refuses UPDATE and DELETE.
CREATE TABLE IF NOT EXISTS audit_events (
    event_id       BIGSERIAL PRIMARY KEY,
    thread_id      TEXT NOT NULL,
    submission_id  TEXT,
    step           TEXT NOT NULL,               -- node name, e.g. policy_decision
    actor          TEXT NOT NULL DEFAULT 'system',   -- 'system', an agent name, or a reviewer id
    detail         JSONB NOT NULL DEFAULT '{}',
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS audit_events_thread_idx ON audit_events (thread_id, event_id);

CREATE OR REPLACE FUNCTION audit_events_append_only() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'audit_events is append-only';
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS audit_events_no_change ON audit_events;
CREATE TRIGGER audit_events_no_change
    BEFORE UPDATE OR DELETE ON audit_events
    FOR EACH ROW EXECUTE FUNCTION audit_events_append_only();
