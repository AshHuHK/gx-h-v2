import unittest

from gx_core.persistence import store
from gx_core.p0 import module_hierarchy, research_page, v62_reports
from .test_wave2_brain_autonomy import _open_wave25_study


class ReviewProvenance(unittest.TestCase):
    def test_distinct_findings_on_one_original(self):
        study = _open_wave25_study(self)
        ref, other = study.materials[:2]
        def flag(actor, source, finding):
            store.append_event(study.conn, run_id=study.run_id,
                               kind=module_hierarchy.EVENT_COUNTEREVIDENCE_FLAGGED, actor=actor,
                               subject_kind="artifact", subject_id=f"flag-{actor}-{source}",
                               payload={"actor_thread_id":actor, "summary":finding, "source_refs":[source]})
        flag("unit-reader", ref, "Wrong units")
        flag("row-reader", ref, "Repeated row")
        items = v62_reports.substantive_counterevidence(study.conn, study.run_id)
        text = "\n".join(research_page._substantive_counterevidence_section(items, True))
        for part in ("2 名核验者、1 份原件", "Wrong units", "Repeated row", ref):
            self.assertIn(part, text)
        flag("row-reader", other, "Unmatched condition")
        items = v62_reports.substantive_counterevidence(study.conn, study.run_id)
        self.assertEqual(v62_reports.review_provenance_counts(items),
                         {"reviewer_count":2, "original_document_count":2, "independent_experiment_count":None})
