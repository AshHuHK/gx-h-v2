-- Versioned replacement for the trigger installed by evidence_origin.sql.
DROP TRIGGER gx_source_withdrawal_observed;
CREATE TRIGGER gx_source_withdrawal_observed AFTER UPDATE OF status, retraction_status ON sources
WHEN (NEW.status IS 'RETRACTED' OR NEW.retraction_status IS 'RETRACTED')
    AND OLD.status IS NOT 'RETRACTED' AND OLD.retraction_status IS NOT 'RETRACTED'
BEGIN
    INSERT INTO events(run_id,ts,kind,actor,subject_kind,subject_id,new_state,payload_json)
    VALUES(NEW.namespace,strftime('%Y-%m-%dT%H:%M:%fZ','now'),'evidence.withdrawal.observed',
           'gx:source','source',NEW.source_id,'RETRACTED',json_object('artifact_ref',NEW.blob_artifact_ref));
END;
