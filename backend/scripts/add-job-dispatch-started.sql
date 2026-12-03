-- Apply before deploying the Worker that claims RunPod dispatches.
ALTER TABLE jobs ADD COLUMN dispatch_started_at INTEGER;
