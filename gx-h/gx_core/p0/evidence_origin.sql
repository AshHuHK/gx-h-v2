CREATE INDEX gx_sources_by_instance ON sources(namespace,blob_artifact_ref,blob_sha256);

-- A directly recorded withdrawal is evidence at the date we observed it. Its onset
-- is unknown unless a source transition or an earlier close snapshot dates it.
CREATE TRIGGER gx_source_withdrawal_observed AFTER UPDATE OF retraction_status ON sources
WHEN NEW.retraction_status = 'RETRACTED' AND OLD.retraction_status IS NOT 'RETRACTED'
BEGIN
    INSERT INTO events(run_id,ts,kind,actor,subject_kind,subject_id,new_state,payload_json)
    VALUES(NEW.namespace,strftime('%Y-%m-%dT%H:%M:%fZ','now'),'evidence.withdrawal.observed',
           'gx:source','source',NEW.source_id,'RETRACTED',json_object('artifact_ref',NEW.blob_artifact_ref));
END;
