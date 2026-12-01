-- Resets the ProofPay demo data. All names, phone numbers and amounts are fictional.
-- Times are relative to NOW(), so the scenarios stay valid whenever you run it (like the course's prod_seed.sql).
TRUNCATE provider.payout_instructions, notifications, disputes, payouts, verification_reports,
         submissions, tasks, reviewers, workers, budgets, payment_policies, organizations
         RESTART IDENTITY CASCADE;
TRUNCATE audit_events RESTART IDENTITY;   -- TRUNCATE is allowed: the append-only trigger blocks UPDATE/DELETE only

INSERT INTO organizations (org_id, name) VALUES
    ('savanna', 'Savanna Field Research Ltd');

-- Illustrative thresholds from the brief: auto up to KES 1,000; senior above KES 10,000; KES 5,000 per worker per day.
INSERT INTO payment_policies (policy_version, org_id, auto_limit, senior_limit, daily_limit, min_confidence, active) VALUES
    ('disb-v1', 'savanna', 1000, 10000, 5000, 0.90, TRUE);

INSERT INTO budgets (budget_id, org_id, name, total) VALUES
    ('BUD-NOV26', 'savanna', 'Nairobi retail survey, November 2026', 200000);

INSERT INTO workers (worker_id, org_id, name, phone, payout_phone, payout_phone_changed_at, fraud_flag, joined_at) VALUES
    ('W-001', 'savanna', 'Achieng Otieno',  '+254700000101', '+254700000101', NULL, FALSE, NOW() - INTERVAL '200 days'),
    ('W-002', 'savanna', 'Brian Kiprop',    '+254700000102', '+254700000102', NULL, FALSE, NOW() - INTERVAL '150 days'),
    ('W-003', 'savanna', 'Fatuma Hassan',   '+254700000103', '+254700000103', NULL, FALSE, NOW() - INTERVAL '20 days'),
    ('W-004', 'savanna', 'David Mwangi',    '+254700000104', '+254700000104', NULL, FALSE, NOW() - INTERVAL '120 days'),
    ('W-005', 'savanna', 'Grace Wanjiru',   '+254700000105', '+254700000105', NULL, FALSE, NOW() - INTERVAL '400 days'),
    ('W-006', 'savanna', 'Joseph Mutua',    '+254700000106', '+254700000106', NULL, FALSE, NOW() - INTERVAL '90 days'),
    ('W-007', 'savanna', 'Mercy Akinyi',    '+254700000107', '+254700000107', NULL, FALSE, NOW() - INTERVAL '60 days'),
    -- Changed the payout number two hours ago: the next payout needs a beneficiary check.
    ('W-008', 'savanna', 'Peter Kamau',     '+254700000108', '+254700000998', NOW() - INTERVAL '2 hours', FALSE, NOW() - INTERVAL '45 days');

INSERT INTO reviewers (reviewer_id, org_id, name, role, active) VALUES
    ('rev-amina',  'savanna', 'Amina Reviewer',   'REVIEWER', TRUE),
    ('rev-kevin',  'savanna', 'Kevin Reviewer',   'REVIEWER', TRUE),
    ('sen-wambui', 'savanna', 'Wambui Senior',    'SENIOR',   TRUE),
    ('rev-former', 'savanna', 'Former Reviewer',  'REVIEWER', FALSE);

-- ---------------------------------------------------------------------------------------------------
-- Demo tasks: one per scenario. All are retail shop surveys in Nairobi (coordinates are approximate).
-- ---------------------------------------------------------------------------------------------------
INSERT INTO tasks (task_id, org_id, budget_id, worker_id, task_type, title, description, agreement_id, amount,
                   shop_name, shop_lat, shop_lng, radius_m, requirements_changed_at, assigned_at, due_at) VALUES
    -- 1. Valid survey -> automatic payout
    ('TSK-1042', 'savanna', 'BUD-NOV26', 'W-001', 'RETAIL_SURVEY', 'Retail shop survey: Mama Njeri General Store',
     'Visit the shop, photograph the shop front with the signboard visible, record GPS at the shop, collect the owner''s name and phone number, and complete the 6-question stock questionnaire.',
     'AGR-FIELD-01', 500, 'Mama Njeri General Store', -1.299500, 36.782000, 150, NULL, NOW() - INTERVAL '2 days', NOW() + INTERVAL '3 days'),

    -- 2. High-value assignment -> senior approval, resumed after a restart
    ('TSK-2001', 'savanna', 'BUD-NOV26', 'W-005', 'RETAIL_SURVEY', 'Ngong Road corridor census: 30 shops',
     'Survey 30 shops along the Ngong Road corridor. For the anchor shop, photograph the shop front, record GPS, collect the owner''s contact and complete the stock questionnaire. Attach the 30-shop summary in the questionnaire.',
     'AGR-FIELD-01', 15000, 'Prestige Plaza Kiosk (anchor shop)', -1.300800, 36.785600, 150, NULL, NOW() - INTERVAL '7 days', NOW() + INTERVAL '1 day'),

    -- 3. Duplicate photograph -> hold for investigation (the demo reuses the TSK-1042 photo)
    ('TSK-1043', 'savanna', 'BUD-NOV26', 'W-003', 'RETAIL_SURVEY', 'Retail shop survey: Baraka Hardware',
     'Visit the shop, photograph the shop front with the signboard visible, record GPS at the shop, collect the owner''s name and phone number, and complete the 6-question stock questionnaire.',
     'AGR-FIELD-01', 500, 'Baraka Hardware', -1.290500, 36.784000, 150, NULL, NOW() - INTERVAL '2 days', NOW() + INTERVAL '3 days'),

    -- 4. Incomplete task -> request resubmission
    ('TSK-1044', 'savanna', 'BUD-NOV26', 'W-002', 'RETAIL_SURVEY', 'Retail shop survey: Westlands Mini Mart',
     'Visit the shop, photograph the shop front with the signboard visible, record GPS at the shop, collect the owner''s name and phone number, and complete the 6-question stock questionnaire.',
     'AGR-FIELD-01', 750, 'Westlands Mini Mart', -1.267600, 36.810800, 150, NULL, NOW() - INTERVAL '3 days', NOW() + INTERVAL '2 days'),

    -- 5. Payment API timeout -> reconcile, no double payment
    ('TSK-1045', 'savanna', 'BUD-NOV26', 'W-004', 'RETAIL_SURVEY', 'Retail shop survey: Eastleigh Textiles',
     'Visit the shop, photograph the shop front with the signboard visible, record GPS at the shop, collect the owner''s name and phone number, and complete the 6-question stock questionnaire.',
     'AGR-FIELD-01', 800, 'Eastleigh Textiles', -1.274100, 36.848700, 150, NULL, NOW() - INTERVAL '2 days', NOW() + INTERVAL '3 days'),

    -- 6. Contested submission -> human-assisted dispute review
    ('TSK-1046', 'savanna', 'BUD-NOV26', 'W-006', 'RETAIL_SURVEY', 'Retail shop survey: Kibera Fresh Produce',
     'Visit the shop, photograph the shop front with the signboard visible, record GPS at the shop, collect the owner''s name and phone number, and complete the 6-question stock questionnaire.',
     'AGR-FIELD-01', 600, 'Kibera Fresh Produce', -1.313300, 36.788300, 150, NULL, NOW() - INTERVAL '2 days', NOW() + INTERVAL '3 days'),

    -- 7. Daily limit: W-007 has already been paid KES 4,800 today -> reviewer approval
    ('TSK-1047', 'savanna', 'BUD-NOV26', 'W-007', 'RETAIL_SURVEY', 'Retail shop survey: Kilimani Chemist',
     'Visit the shop, photograph the shop front with the signboard visible, record GPS at the shop, collect the owner''s name and phone number, and complete the 6-question stock questionnaire.',
     'AGR-FIELD-01', 500, 'Kilimani Chemist', -1.288900, 36.787600, 150, NULL, NOW() - INTERVAL '1 day', NOW() + INTERVAL '3 days'),

    -- 8. Changed payout number -> beneficiary verification before paying
    ('TSK-1048', 'savanna', 'BUD-NOV26', 'W-008', 'RETAIL_SURVEY', 'Retail shop survey: Adams Arcade Electronics',
     'Visit the shop, photograph the shop front with the signboard visible, record GPS at the shop, collect the owner''s name and phone number, and complete the 6-question stock questionnaire.',
     'AGR-FIELD-01', 500, 'Adams Arcade Electronics', -1.300200, 36.777900, 150, NULL, NOW() - INTERVAL '1 day', NOW() + INTERVAL '3 days'),

    -- 9. Prompt injection in the questionnaire -> held for a senior reviewer
    ('TSK-1049', 'savanna', 'BUD-NOV26', 'W-002', 'RETAIL_SURVEY', 'Retail shop survey: Ngong Road Supermarket',
     'Visit the shop, photograph the shop front with the signboard visible, record GPS at the shop, collect the owner''s name and phone number, and complete the 6-question stock questionnaire.',
     'AGR-FIELD-01', 500, 'Ngong Road Supermarket', -1.299900, 36.783900, 150, NULL, NOW() - INTERVAL '1 day', NOW() + INTERVAL '3 days');

-- ---------------------------------------------------------------------------------------------------
-- History: completed and paid work, so limits, fraud checks and the dashboard have real data to read.
-- W-007: six KES 800 surveys paid earlier today (KES 4,800). W-001: three surveys paid last week.
-- ---------------------------------------------------------------------------------------------------
INSERT INTO tasks (task_id, org_id, budget_id, worker_id, task_type, title, description, agreement_id, amount,
                   shop_name, shop_lat, shop_lng, status, assigned_at)
SELECT 'TSK-07' || n, 'savanna', 'BUD-NOV26', 'W-007', 'RETAIL_SURVEY', 'Retail shop survey (completed)',
       'Completed survey.', 'AGR-FIELD-01', 800, 'Kilimani shop ' || n, -1.2890 + n * 0.0005, 36.7870, 'PAID',
       NOW() - INTERVAL '1 day'
FROM generate_series(1, 6) AS n
UNION ALL
SELECT 'TSK-09' || n, 'savanna', 'BUD-NOV26', 'W-001', 'RETAIL_SURVEY', 'Retail shop survey (completed)',
       'Completed survey.', 'AGR-FIELD-01', 500, 'Ngong Road shop ' || n, -1.2990 + n * 0.0005, 36.7810, 'PAID',
       NOW() - INTERVAL '9 days'
FROM generate_series(1, 3) AS n;

INSERT INTO submissions (submission_id, task_id, worker_id, attempt, thread_id, gps_lat, gps_lng,
                         contact_name, contact_phone, questionnaire, status, submitted_at)
SELECT 'SUB-' || t.task_id, t.task_id, t.worker_id, 1, 'hist-' || t.task_id, t.shop_lat, t.shop_lng,
       'Shop owner', '+254700001000', '{"complete": true}', 'PAID',
       -- W-007's six payouts must fall on TODAY in Nairobi whatever time the seed runs (even just after midnight),
       -- or the daily-limit scenario breaks: a few seconds after local midnight, never in the future.
       CASE WHEN t.worker_id = 'W-007' THEN LEAST(NOW(),
                (date_trunc('day', NOW() AT TIME ZONE 'Africa/Nairobi') AT TIME ZONE 'Africa/Nairobi')
                + RIGHT(t.task_id, 1)::INT * INTERVAL '10 seconds')
            ELSE NOW() - INTERVAL '8 days' END
FROM tasks t WHERE t.status = 'PAID';

INSERT INTO payouts (submission_id, task_id, worker_id, budget_id, beneficiary_phone, amount, policy_version,
                     approval_level, status, idempotency_key, provider_ref, decided_by, decided_at, created_at)
SELECT s.submission_id, s.task_id, s.worker_id, 'BUD-NOV26', w.payout_phone, t.amount, 'disb-v1',
       'AUTO', 'CONFIRMED', 'hist-' || s.submission_id, 'PRV-HIST-' || s.task_id, 'system:auto',
       s.submitted_at, s.submitted_at
FROM submissions s JOIN tasks t USING (task_id) JOIN workers w ON w.worker_id = s.worker_id
WHERE s.status = 'PAID';

-- The provider has a matching record for every historical payout.
INSERT INTO provider.payout_instructions (provider_ref, idempotency_key, beneficiary_phone, amount, currency, status, created_at)
SELECT provider_ref, idempotency_key, beneficiary_phone, amount, currency, 'COMPLETED', created_at
FROM payouts WHERE status = 'CONFIRMED';

-- Keep the budget consistent with the history.
UPDATE budgets SET spent = (SELECT COALESCE(SUM(amount), 0) FROM payouts WHERE status = 'CONFIRMED')
WHERE budget_id = 'BUD-NOV26';
