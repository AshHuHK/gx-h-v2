"""The edges of a job do not depend on how its method copied, serialised or reordered the bound inputs.

Neither they, nor the role and the formal rows of what the job evaluated, depend on what its ports are called.
"""
import json
import re
import unittest

from gx_core.artifacts import ArtifactService
from tests import test_science_input_edges as edges
from tests import test_track25_evaluation_roles as roles
from tests.test_phase1_commit1c import _run_real_job_settle
from tests.test_resolved_project_closure import pair_coordinates

# Each expression is the body of a method's bind function: `positions` maps a role to an input position,
# `selected` holds the host's input references chosen by those positions.
NAMED_SLOTS = (
    "ctx.bind_slots(positions)",
    "json.loads(json.dumps(ctx.bind_slots(positions)))",
    "copy.deepcopy(ctx.bind_slots(positions))",
)
SAME_REFERENCES = ("selected", "copy.deepcopy(selected)")
ANOTHER_KEY_ORDER = ("dict(sorted(ctx.bind_slots(positions).items()))", "dict(reversed(list(selected.items())))")
VALUES_ONLY = (
    "json.loads(json.dumps(selected))",
    "{role: ''.join(list(ref)) for role, ref in selected.items()}",
    "{role: ref.encode().decode() for role, ref in selected.items()}",
)
# The two ports of the binding scenario under other names. Where a method declares nothing, the host reads the
# names of the second pair: the first as read-only, the second as a governed structural port. The method below
# declares the opposite. `target_spec` and `evaluation_criteria` are not used as names here or in the comparison:
# they are the roles under which the host itself receives the frozen documents of a job.
PORT_NAMES = (("readings", "control"), ("controls", "parent_cohort"), ("subject", "population"))
DECLARED_PURPOSES = ("general_downstream", "audit_readonly")
# The subject port and the parent port of the comparison below.
COMPARISON_PORTS = (("structure", "parent_cohort"), ("subject", "population"), ("backbone", "sequence_cohort"),
                    ("controls", "candidate_cohort"))


def under_port_numbers(record, ports):
    """What a binding recorded, with each port, the artifact and its producer named by what they are."""
    text = json.dumps({key: value for key, value in record.items() if key != "uses"}, sort_keys=True)
    names = {record["artifact"]: "artifact", record["producer"]: "producer",
             **{port: f"port {index}" for index, port in enumerate(ports)}}
    return json.loads(re.sub("|".join(f'"{re.escape(name)}"' for name in names),
                             lambda found: json.dumps(names[found.group()[1:-1]]), text))


def closed_comparison(subject_port, parent_port, order):
    """The closed evidence table of a run that compared a subject with its parent cohort.

    The parent cohort is the output of an earlier job of the run. One comparison names the admitted coordinates as
    its parent match; a second one names coordinates that were not admitted.
    """
    fixture = roles.RoleEvidenceExport()
    try:
        study, work = fixture.study()
        assets = ArtifactService(study.conn)

        def pin(role, ref):
            return {"role": role, "artifact_ref": ref, "sha256": assets.describe(ref)["sha256"]}

        coordinates = assets.publish_bytes(
            namespace=f"{study.run_id}/inputs", rel_path="sample.cif", kind="mmcif_structure",
            data=pair_coordinates().encode(), media_type="chemical/x-cif", run_id=study.run_id)
        parent = fixture.settle(study, "job-parent", "seed-design",
                                {"parent.json": fixture.cohort([fixture.row("Parent", "initial")])})["parent.json"]
        for name, matched in (("Proven", coordinates.sha256), ("Unproven", "0" * 64)):
            row = fixture.row(name, "review-" + name)
            row["evaluation_lineage"].update(
                parent_cohort_sha256=assets.describe(parent)["sha256"], parent_match_type="exact_structure_sha256",
                parent_match_evidence={"matched_sha256": matched})
            inputs = [pin(parent_port, parent), pin(subject_port, coordinates.artifact_ref),
                      pin("evaluation_criteria", fixture.criteria)]
            result = _run_real_job_settle(
                study.conn, assets, run_id=study.run_id, job_id="job-" + name, capability_id="independent-comparison",
                capability_version="1", admission_inputs=inputs[::order],
                outputs_contract=[{"kind": "gx_candidate_cohort", "name": "evaluation.json", "required": True}],
                staged_files={"evaluation.json": json.dumps(fixture.cohort([row])).encode()})
            assert result["status"] == "SUCCEEDED", dict(result)
        return fixture.export(study, work)[0]["evidence_table"]
    finally:
        fixture.doCleanups()


def with_numbered_references(table):
    """The formal content of a table, each artifact reference replaced by the order in which it first appears.

    The measurement key is left out: it is a digest over one of those references.
    """
    formal = {key: table[key] for key in ("evaluation_records", "rows", "molecule_adjudications", "summary_facts")}
    text = json.dumps(formal, sort_keys=True, default=str)
    numbers = {}
    text = re.sub(r"gxa_[0-9a-z]+", lambda found: f"artifact {numbers.setdefault(found.group(), len(numbers))}", text)

    def without_keys(value):
        if isinstance(value, dict):
            return {key: without_keys(item) for key, item in value.items() if key != "measurement_key"}
        return [without_keys(item) for item in value] if isinstance(value, list) else value

    return without_keys(json.loads(text))


class BindingRepresentations(unittest.TestCase):
    """One artifact reaches two roles, once directly and once through a named port, in both input orders.

    The scenario binds, restarts before submission, runs, and reuses the job from a second node; it compares the
    recorded edges, roles, consumption checks, job and result between the two nodes.
    """

    def exercise(self, **options):
        study = edges.InputOccurrences()
        try:
            study.exercise_binding(**options)
        finally:
            study.doCleanups()

    def test_default_binding_in_declared_order(self):
        self.exercise(reverse=False)

    def test_binding_that_names_its_slots_keeps_its_edges_through_any_copy_or_serialisation(self):
        for binder in NAMED_SLOTS:
            with self.subTest(binder=binder):
                self.exercise(reverse=True, binder=binder)

    def test_binding_that_returns_the_host_references_keeps_its_edges(self):
        for binder in SAME_REFERENCES:
            with self.subTest(binder=binder):
                self.exercise(reverse=True, binder=binder)

    # Open at e217d76: the recorded edges are listed in the key order of the mapping the method returned.
    # Not a Stage 0 item; the order of input_edges is settled with M2.
    @unittest.expectedFailure
    def test_binding_returned_in_another_key_order_records_the_same_edges(self):
        for binder in ANOTHER_KEY_ORDER:
            self.exercise(reverse=True, binder=binder)

    def test_binding_rebuilt_from_values_alone_is_recorded_as_unknown_with_every_candidate_edge(self):
        # Two roles hold the same reference, so its text alone cannot say which slot fed which role.
        # Roles, job, reuse and result are the same; the edge is recorded as unknown, not guessed.
        for binder in VALUES_ONLY:
            with self.subTest(binder=binder):
                self.exercise(reverse=True, binder=binder, known=False)


class PortNames(unittest.TestCase):
    """The binding scenario above, with the two ports of its method under other names."""

    def bindings(self, **options):
        recorded = {}
        for ports in PORT_NAMES:
            study = edges.InputOccurrences()
            try:
                recorded[ports] = study.exercise_binding(reverse=True, ports=ports, **options)
            finally:
                study.doCleanups()
        return recorded

    def test_method_that_declares_the_purposes_of_its_ports_records_the_same_edges_under_any_names(self):
        recorded = self.bindings(purposes=DECLARED_PURPOSES)
        for ports, record in recorded.items():
            with self.subTest(ports=ports):
                self.assertEqual(under_port_numbers(record, ports),
                                 under_port_numbers(recorded[PORT_NAMES[0]], PORT_NAMES[0]))
                # Binding, the check after the restart and the reuse by the second node resolved one use per port.
                self.assertEqual(record["uses"], [{("general_downstream", True)}, {("audit_readonly", False)}])

    # Open at 810cfe5: a port for which the method declares no purpose is read by its name
    # (consumption_gate.resolve_port_purpose: the names reserved as read-only, and its last level).
    @unittest.expectedFailure
    def test_method_that_declares_no_purpose_has_its_ports_used_the_same_under_any_names(self):
        recorded = self.bindings()
        for ports, record in recorded.items():
            self.assertEqual(under_port_numbers(record, ports),
                             under_port_numbers(recorded[PORT_NAMES[0]], PORT_NAMES[0]))
        self.assertEqual([record["uses"] for record in recorded.values()],
                         [recorded[PORT_NAMES[0]]["uses"]] * len(PORT_NAMES))


class ClosedEvaluations(unittest.TestCase):
    """One comparison, admitted through ports of other names and with its inputs listed in either order."""

    @classmethod
    def setUpClass(cls):
        cls.tables = {(ports, order): closed_comparison(*ports, order)
                      for ports in COMPARISON_PORTS for order in (1, -1)}

    def test_role_of_each_closed_evaluation_is_the_same_under_any_port_names_and_input_order(self):
        for variant, table in self.tables.items():
            with self.subTest(variant=variant):
                # A proven candidate keeps its role under a renamed port, and renaming a port proves none.
                self.assertEqual(
                    {record["candidate"]: (record["eval_role"], record["origin_kind"], record.get("role_assessment"),
                                           record.get("affects_promotion"))
                     for record in table["evaluation_records"]},
                    {"Parent": ("candidate_eval", "de_novo", None, None),
                     "Proven": ("candidate_eval", "de_novo", None, None),
                     "Unproven": ("UNKNOWN", "UNKNOWN", "EVALUATION_ROLE_UNPROVEN", False)})
                self.assertEqual({(row["candidate"], row["eval_role"]) for row in table["rows"]},
                                 {("Parent", "candidate_eval"), ("Proven", "candidate_eval"), ("Unproven", "UNKNOWN")})

    # Open at 810cfe5: the lineage chain of a row follows the producers of the inputs admitted under five port
    # names (evidence_audit_closeout._trace_lineage_chain), so the chain changes with the name of the parent port.
    @unittest.expectedFailure
    def test_formal_rows_are_the_same_under_any_port_names_and_input_order(self):
        first = with_numbered_references(next(iter(self.tables.values())))
        for table in self.tables.values():
            self.assertEqual(with_numbered_references(table), first)


if __name__ == "__main__":
    unittest.main()
