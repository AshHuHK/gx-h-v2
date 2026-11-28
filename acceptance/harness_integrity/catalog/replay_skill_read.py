"""Seed an instrument assignment on the previous station and replay it after an in-place upgrade."""
import argparse
from dataclasses import asdict
import json
from pathlib import Path
from unittest.mock import patch

from acceptance.harness_integrity.catalog.test_proposal import Proposal
from acceptance.v622.test_close import CloseStudy
from acceptance.v62a.interleavings_fixture import Actor, draft
from gx_core.artifacts import ArtifactService
from gx_core.domain.ids import sha256_of_obj

QUERY = {"kind": "skill", "reference": "percentile-comparability@1"}
DECISION = {"decision": dict(draft(), rationale="Await the pressure instrument's percentile definition.")}


def seed(folder):
    fixture = Proposal()
    with patch.dict("os.environ", GX_HARNESS_CATALOG_STATES=str(folder)):
        try:
            study, lead = fixture.study()
            worker = fixture.worker(study, "pressure-review", study.materials)
            old = study.call(worker, "gx_query_catalog", QUERY, "before-upgrade")
            assert old["kind"] == "skill" and old["status"] == "available" and "source_ref" not in old
            prior = study.call(lead, "gx_decide_revision", DECISION, "accepted")
            assert prior["task_status"] == "ACCEPTED"
            return {"directory": str(study.directory), "lead": asdict(lead), "worker": asdict(worker),
                    "query": old, "accepted": prior, "head": study.head(),
                    "decision_sha256": ArtifactService(study.conn).describe(prior["decision_ref"])["sha256"]}
        finally:
            fixture.doCleanups()


def resume(saved):
    with CloseStudy(saved["directory"], reopen=True) as study:
        worker = study.bind(saved["worker"]["task_id"])
        assert asdict(worker) == saved["worker"]
        old = study.call(worker, "gx_query_catalog", QUERY, "before-upgrade")
        assert old == saved["query"]
        prior = study.call(Actor(**saved["lead"]), "gx_decide_revision", DECISION, "accepted")
        assert prior == saved["accepted"] and study.head() == saved["head"]
        artifacts = ArtifactService(study.conn)
        assert artifacts.describe(prior["decision_ref"])["sha256"] == saved["decision_sha256"]
        assert study.conn.execute("SELECT COUNT(*) FROM artifacts WHERE kind='research_knowledge_skill_card'").fetchone()[0] == 0
        fresh = study.call(worker, "gx_query_catalog", QUERY, "fresh-on-same-assignment")
        assert fresh["spec"] == old["spec"] and artifacts.read_json(fresh["source_ref"]) == fresh["spec"]
        report = study.report(worker, fresh["source_ref"], text="Obtain the pooling axis before comparing pressure percentiles.")
        assert fresh["source_ref"] in report["source_refs"]
        return {"transport": "controlled native callbacks", "run_id": study.run_id, "exact_replay": True,
                "historical_callback_sha256": sha256_of_obj(old), "historical_callback_has_source_ref": "source_ref" in old,
                "historical_decision_ref": prior["decision_ref"], "historical_decision_sha256": saved["decision_sha256"],
                "fresh_source_ref": fresh["source_ref"], "fresh_report_ref": report["report_ref"],
                "package_sha256": fresh["spec"]["digest"], "jobs": study.conn.execute("SELECT count(*) FROM jobs").fetchone()[0]}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("seed", "resume"))
    parser.add_argument("folder", type=Path)
    args = parser.parse_args()
    folder = args.folder.resolve()
    folder.mkdir(exist_ok=True, parents=True)
    wire = folder / "original.json"
    if args.action == "seed":
        with wire.open("x") as output:
            json.dump(seed(folder), output, indent=2)
    else:
        print(json.dumps(resume(json.loads(wire.read_bytes())), indent=2))
