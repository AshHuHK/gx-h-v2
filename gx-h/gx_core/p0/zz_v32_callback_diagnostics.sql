-- Passive metadata on the existing observation. No new receipt, replay or grant.
ALTER TABLE p0_response_tools ADD COLUMN diagnostic_json TEXT;
