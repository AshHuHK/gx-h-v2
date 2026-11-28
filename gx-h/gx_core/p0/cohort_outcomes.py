"""Project distinct cohort outcomes from generated batches, decisions and scoped measurements."""
from collections import defaultdict


class CohortOutcomes:
    def __init__(self, filter_stage, evaluation_stages, include_members):
        self.filter_stage = filter_stage
        self.by_stage = {stage: set() for stage in evaluation_stages}
        self.include_members = include_members
        self.generated = set()
        self.passed = set()
        self.technical_failures = set()
        self.eliminated = set()
        self.origins = defaultdict(list)
        self.members_by_artifact = {}

    def record_batch(self, pin, records):
        """A publication can carry an identity forward only from one of its bound input batches."""
        generated = pin.get("kind") == "generated_cohort" and pin["nature"] in ("analysis", "model_prediction")
        disposition = pin.get("kind") == "cohort_disposition" and pin["nature"] in ("analysis", "observed")
        parents = set().union(*(self.members_by_artifact.get(p["artifact_ref"], ()) for p in pin["source_inputs"]))
        carried = set()
        for row in records:
            key, technical = row["member_key"], row["technical_status"]
            if generated:
                if technical == "succeeded":
                    carried.add(key)
                    self.generated.add(key)
                    if self.include_members:
                        self.origins[key].append({"route": pin["route"], "job_id": pin["job_id"], "owner": pin["owner"],
                                                  "artifact_ref": pin["artifact_ref"], "record_id": row["record_id"]})
                elif technical == "failed":
                    self.technical_failures.add(key)
            elif key in parents:
                carried.add(key)
                if disposition:
                    if technical == "failed":
                        self.technical_failures.add(key)
                    elif row["scientific_status"] == "negative":
                        self.eliminated.add(key)
                    elif row["scientific_status"] == "positive" and pin["stage"] == self.filter_stage:
                        self.passed.add(key)
        self.members_by_artifact[pin["artifact_ref"]] = carried

    def record_measurement(self, stage, key, source_ref):
        if stage in self.by_stage and key in self.members_by_artifact.get(source_ref, ()):
            self.by_stage[stage].add(key)

    def result(self):
        sets = {"unique_entities_generated": self.generated, "passed_stage1_filter": self.passed,
                "technical_failures": self.technical_failures, "scientifically_eliminated": self.eliminated}
        if self.by_stage:
            intersection = "completed_both_stage2" if len(self.by_stage) == 2 else "completed_all_selected_evaluations"
            sets[intersection] = set.intersection(*self.by_stage.values())
        stage_fields = {}
        for stage, keys in self.by_stage.items():
            field = "completed_" + stage
            if field in sets:
                field = "stage:" + field
            stage_fields[stage] = field
            sets[field] = keys
        result = {"filter_stage": self.filter_stage, "evaluation_stages": stage_fields,
                  "counts": {name: len(keys) for name, keys in sets.items()}}
        if self.include_members:
            result.update(members={name: sorted(keys) for name, keys in sets.items()},
                          provenance_routes=dict(self.origins))
        return result
