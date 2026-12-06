"""Project previously released condition formats into the common annotated field mapping."""

_ASSAY_V1_FIELDS = {"parent_id": None, "substrate_id": None, "temperature_c": "degC",
                    "ph": "pH", "duration_minutes": "min"}


def condition_fields(document):
    if document.get("schema") == "gx.glycosidase_activity_assay/1":
        return {name: {"role": "specified", "required_value": document[name], **({"unit": unit} if unit else {})}
                for name, unit in _ASSAY_V1_FIELDS.items() if name in document}
    return document.get("conditions")


def intrinsic_scale(field, condition):
    """A worker explicitly attesting pH under the declared pH scale already reports the scale value."""
    return "pH" if field == "ph" and condition.get("unit") == "pH" else None
