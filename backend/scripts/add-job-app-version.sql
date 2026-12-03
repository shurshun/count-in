-- Apply once to existing databases before deploying the Worker that writes app_version.
ALTER TABLE jobs ADD COLUMN app_version TEXT;
