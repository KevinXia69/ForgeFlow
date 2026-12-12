-- NULL is an unstarted (or legacy) attempt. An empty input list is a real
-- snapshot. Keep the original effect payload and its recovery hash intact.
ALTER TABLE control_effects ADD COLUMN worker_binding jsonb;
