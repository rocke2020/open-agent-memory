-- An empty check also starts the next 24-hour interval. No implicit opt-in.
ALTER TABLE users ADD COLUMN last_insight_review_check_at timestamptz;
