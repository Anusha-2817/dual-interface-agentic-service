-- Demo users for the main database. Loaded once by the Postgres container on
-- first start (after roles.sql and schema.sql). Never loaded into the test
-- database. Fixed ids so the README, curl examples and the Group A evals can
-- refer to them.

INSERT INTO users (id, email, display_name, timezone) VALUES
    ('11111111-1111-4111-8111-111111111111', 'alice@example.com', 'Alice Organizer', 'Europe/London'),
    ('22222222-2222-4222-8222-222222222222', 'bob@example.com',   'Bob Member',      'America/New_York'),
    ('33333333-3333-4333-8333-333333333333', 'carol@example.com', 'Carol Member',    'Asia/Kolkata'),
    ('44444444-4444-4444-8444-444444444444', 'dave@example.com',  'Dave Member',     'UTC')
ON CONFLICT (id) DO NOTHING;
