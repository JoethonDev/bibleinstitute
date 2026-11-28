CREATE TABLE IF NOT EXISTS lms_load_marker (
    token text PRIMARY KEY,
    seeded_at timestamptz
);

INSERT INTO lms_load_marker (token)
VALUES ('lms-load-disposable:v1')
ON CONFLICT DO NOTHING;
