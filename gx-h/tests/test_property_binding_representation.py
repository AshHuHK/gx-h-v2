"""The edges of a job do not depend on how its method copied, serialised or reordered the bound inputs."""
import unittest

from tests import test_science_input_edges as edges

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


if __name__ == "__main__":
    unittest.main()
