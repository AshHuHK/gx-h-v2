"""Create a sealed CPU archive with the writer checkout on PYTHONPATH, for cross-release replay."""
import argparse
import json
from pathlib import Path
from unittest.mock import patch

from acceptance.v62a.interleavings_fixture import PRODUCT
from acceptance.v622.test_close import CloseStudy, close_decision
from acceptance.v622.test_reports import ReportEvidence
from acceptance.v623.test_close_metrics import EndpointClose
from gx_core.p0 import cli, research_report, v6_native, v621_policy


def record(directory, *, paused=False):
    directory.mkdir(parents=True, exist_ok=True)
    notice = directory / "notice.txt"
    notice.write_text("The observation window remains provisional.")
    sample = PRODUCT / "examples/v62a-data-inventory/grant.json"
    files = [{**f, "path": str((sample.parent / f["path"]).resolve())}
             for f in json.loads(sample.read_bytes())["input_files"]]
    case = EndpointClose()
    try:
        with patch("acceptance.v622.test_reports.Scenario", CloseStudy):
            study, assets, _, _, output, worker = ReportEvidence.measured_output(
                case, directory, input_files=[*files, {"path":str(notice), "role":"source"}])
        report_ref, report, lead, _ = case.report(study, assets, output, worker)
        assert v621_policy.science_execution(study.conn, study.run_id)
        if paused:
            run = study.conn.execute("SELECT * FROM runs WHERE run_id=?", (study.run_id,)).fetchone()
            cli.change_state(study.conn, run, "pause")
            return {"run_id": study.run_id, "state": str(study.state), "report":report_ref}
        source = study.materials[-1]
        study.call(lead, "gx_read_source", {"source_ref":source, "segment_id":"p1"}, "notice")
        proposal = close_decision([report_ref, source])
        proposal["rationale"] = "Coverage {{metric:coverage}} percent."
        proposal["metric_refs"] = [report["verified_metrics"][0]["metric_ref"]]
        accepted = study.call(lead, v6_native.DECIDE, {"decision": proposal}, "seal-metric-phrase")
        study.advance()
        files = research_report.export(study.conn, study.run_id, study.state, {})
        return {"run_id": study.run_id, "source": source, "state": str(study.state),
                "decision": accepted["decision_ref"], "report":report_ref, "paths":files}
    finally:
        case.doCleanups()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--paused", action="store_true")
    args = parser.parse_args()
    print(json.dumps(record(args.directory, paused=args.paused)))
