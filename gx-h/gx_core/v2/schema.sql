PRAGMA journal_mode=WAL;
PRAGMA synchronous=FULL;
PRAGMA foreign_keys=ON;
PRAGMA recursive_triggers=ON;
CREATE TABLE schema_meta(key TEXT PRIMARY KEY,value TEXT NOT NULL) STRICT;
CREATE TABLE runs(run_id TEXT PRIMARY KEY,project_ref TEXT NOT NULL,status TEXT NOT NULL,
 control_epoch INTEGER NOT NULL DEFAULT 0,pins_json TEXT NOT NULL) STRICT;
CREATE TRIGGER advance_run_control_epoch AFTER UPDATE OF status ON runs
 WHEN NEW.status<>OLD.status AND (NEW.status IN ('PAUSED','CANCELLED') OR OLD.status='PAUSED')
 BEGIN UPDATE runs SET control_epoch=OLD.control_epoch+1 WHERE run_id=NEW.run_id; END;
CREATE TABLE coordinator_leases(run_id TEXT PRIMARY KEY REFERENCES runs,owner TEXT NOT NULL,
 epoch INTEGER NOT NULL,expires_at INTEGER NOT NULL) STRICT;
CREATE TABLE events(event_id INTEGER PRIMARY KEY,run_id TEXT NOT NULL REFERENCES runs,ts INTEGER NOT NULL,
 kind TEXT NOT NULL,actor TEXT NOT NULL,subject_id TEXT,payload_json TEXT NOT NULL) STRICT, WITHOUT ROWID;
CREATE INDEX events_run ON events(run_id,event_id);
CREATE TRIGGER ev_u BEFORE UPDATE ON events BEGIN SELECT RAISE(ABORT,'append only'); END;
CREATE TRIGGER ev_d BEFORE DELETE ON events BEGIN SELECT RAISE(ABORT,'append only'); END;
CREATE TRIGGER ev_i BEFORE INSERT ON events WHEN NEW.event_id<=coalesce((SELECT max(event_id) FROM events),0)
 BEGIN SELECT RAISE(ABORT,'append only'); END;
CREATE TABLE artifacts(ref TEXT PRIMARY KEY,run_id TEXT NOT NULL REFERENCES runs,sha256 TEXT NOT NULL,
 bytes INTEGER NOT NULL CHECK(bytes>=0),media_type TEXT NOT NULL,object_type TEXT,schema_ref TEXT,origin_ref TEXT NOT NULL) STRICT;
CREATE TABLE idempotency(run_id TEXT REFERENCES runs,op_id TEXT,request_sha TEXT NOT NULL,
 response_json TEXT,PRIMARY KEY(run_id,op_id)) STRICT;
CREATE TABLE jobs(job_id TEXT PRIMARY KEY,run_id TEXT NOT NULL,op_id TEXT NOT NULL,attempt_id INTEGER NOT NULL,
 status TEXT NOT NULL,science_key TEXT,ops_sha TEXT NOT NULL,resources_json TEXT NOT NULL,exec_json TEXT NOT NULL,
 admission_ref TEXT NOT NULL REFERENCES artifacts,completion_ref TEXT REFERENCES artifacts,
 UNIQUE(run_id,op_id,attempt_id),FOREIGN KEY(run_id,op_id) REFERENCES idempotency) STRICT;
CREATE INDEX jobs_run ON jobs(run_id,status);
CREATE TABLE job_leases(job_id TEXT PRIMARY KEY REFERENCES jobs,owner TEXT NOT NULL,
 epoch INTEGER NOT NULL,expires_at INTEGER NOT NULL) STRICT;
CREATE TABLE outbox(idempotency_key TEXT PRIMARY KEY,event_id INTEGER NOT NULL REFERENCES events,acked_at INTEGER) STRICT;
CREATE TABLE budgets(budget_ref TEXT PRIMARY KEY,limits_json TEXT NOT NULL,spent_json TEXT NOT NULL) STRICT;
CREATE TABLE budget_reservations(reservation_ref TEXT PRIMARY KEY,budget_ref TEXT NOT NULL REFERENCES budgets,
 job_id TEXT NOT NULL UNIQUE REFERENCES jobs,status TEXT NOT NULL,amounts_json TEXT NOT NULL,actual_json TEXT) STRICT;
