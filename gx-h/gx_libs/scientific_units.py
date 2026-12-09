"""Pinned physical-unit definitions for scalar worker inputs and scientific readings."""
from decimal import Decimal, InvalidOperation, localcontext
from fractions import Fraction
from functools import lru_cache
from math import isfinite, ulp
from operator import eq, ge, gt, le, lt, ne
from tokenize import TokenError

from pint import UnitRegistry
from pint.errors import PintError


@lru_cache(maxsize=1)
def _registry():
    # Fixed scale factors and affine offsets (including 5/9 degrees) are exact.
    return UnitRegistry(non_int_type=Fraction)


def numeric_value(value):
    if isinstance(value, bool):
        return None
    try:
        number = Decimal(str(value))
        return number if number.is_finite() else None
    except InvalidOperation:
        return None


def identity_key(value):
    """A hashable typed JSON identity, shared by endpoint matching and scope groups."""
    if type(value) in (int, float, Decimal):
        number = numeric_value(value)
        return "number", number if number is not None else object()
    if isinstance(value, list):
        return list, tuple(identity_key(v) for v in value)
    if isinstance(value, dict):
        return dict, tuple((k, identity_key(v)) for k, v in sorted(value.items()))
    return type(value), value


def same_value(left, right):
    return identity_key(left) == identity_key(right)


@lru_cache(maxsize=256)
def _unit(symbol, kind=None):
    if not symbol:
        return None
    # pH names acidity in assay/metric records. In the SI prefix grammar pH
    # would otherwise be interpreted as picohenry. ΔK expresses an interval.
    spelling = {"ratio": "1", "fraction": "1", "pH": "1", "ΔK": "K", "delta_K": "K"}.get(symbol, symbol)
    unit = _registry().parse_units(spelling)
    category = {dimension: str(power) for dimension, power in sorted(unit.dimensionality.items())}
    if symbol == "pH":
        category = "acidity"
    elif category == {"[temperature]": "1"}:
        explicit_interval = str(unit).startswith("delta_") or symbol in {"ΔK", "delta_K"}
        if kind == "absolute_temperature" and explicit_interval:
            return None
        interval = explicit_interval or kind == "temperature_difference"
        if interval and str(unit) in {"degree_Celsius", "degree_Fahrenheit"}:
            unit = _registry().parse_units("delta_" + str(unit))
        category = "temperature_difference" if interval else "absolute_temperature"
    elif not category and _registry().get_base_units(unit)[1] == _registry().radian:
        category = "angle"
    return unit, category


def unit_spec(symbol, kind=None):
    if not isinstance(symbol, str):
        return None
    try:
        return _unit(symbol.strip(), kind)
    except (PintError, ValueError, TypeError, ArithmeticError, TokenError, AssertionError):
        return None


def intrinsic_kind(unit):
    """An explicit unit can establish acidity or temperature kind, but dimensions alone cannot."""
    spec = unit_spec(unit)
    return spec[1] if spec and isinstance(spec[1], str) else None


_SAME_KIND = object()


def convert_fraction(value, source_unit, target_unit, *, quantity_kind=None, target_quantity_kind=_SAME_KIND):
    """Convert a finite observation to an exact rational in the destination unit."""
    dst_kind = quantity_kind if target_quantity_kind is _SAME_KIND else target_quantity_kind
    left, right = unit_spec(source_unit, quantity_kind), unit_spec(target_unit, dst_kind)
    number = value if isinstance(value, Fraction) else numeric_value(value)
    if left is None or right is None or number is None or left[1] != right[1]:
        return None
    return Fraction(_registry().Quantity(Fraction(number), left[0]).to(right[0]).magnitude)


def convert_quantity_text(text, target_unit):
    """Read a quantity with its unit from one text field, using the same Pint registry."""
    if not isinstance(text, str):
        return None
    try:
        quantity = _registry().Quantity(text)
        return convert_fraction(quantity.magnitude, str(quantity.units), target_unit)
    except (PintError, ValueError, TypeError, ArithmeticError, TokenError, AssertionError):
        return None


def convert_value(value, source_unit, target_unit, *, quantity_kind=None, target_quantity_kind=_SAME_KIND):
    """Return a Decimal in the destination unit, or None for an unproven conversion."""
    magnitude = convert_fraction(value, source_unit, target_unit,
                                 quantity_kind=quantity_kind, target_quantity_kind=target_quantity_kind)
    if magnitude is None:
        return None
    # Worker argv and metric displays are decimal. Keep finite decimals exact
    # and round a repeating rational only at this representation boundary.
    numerator, denominator = Decimal(magnitude.numerator), Decimal(magnitude.denominator)
    with localcontext() as precision:
        precision.prec = max(50, len(numerator.as_tuple().digits) + magnitude.denominator.bit_length())
        return numerator / denominator


def assess_reading(value, rule, *, unit=None, quantity_kind=None):
    """Apply the frozen endpoint predicate without inferring units or boolean polarity."""
    expected = rule.get("expected", rule.get("threshold"))
    op = rule.get("operator", "==" if "expected" in rule else None)
    if value is None or expected is None:
        return "UNASSESSED"
    threshold_unit = rule.get("unit")
    threshold_kind = rule.get("quantity_kind")
    obs_kind = quantity_kind if quantity_kind is not None else intrinsic_kind(unit)
    dst_kind = threshold_kind if threshold_kind is not None else intrinsic_kind(threshold_unit)
    if threshold_kind and obs_kind != threshold_kind:
        return "UNASSESSED"
    if obs_kind and dst_kind and obs_kind != dst_kind:
        return "UNASSESSED"
    if unit is not None or threshold_unit is not None:
        actual = convert_fraction(value, unit, threshold_unit,
                                  quantity_kind=obs_kind, target_quantity_kind=dst_kind)
        if actual is None:
            return "UNASSESSED"
    elif type(value) in (str, bool):
        if op not in ("==", "!=") or type(value) is not type(expected):
            return "UNASSESSED"
        return "MET" if (value == expected) == (op == "==") else "UNMET"
    else:
        actual = value if isinstance(value, Fraction) else numeric_value(value)
    if actual is None:
        return "UNASSESSED"

    def compare(limit, operator):
        # Observed binary floats can straddle an inclusive physical boundary by one ULP.
        # Counts and exact decimal/string observations keep exact comparisons.
        order = (actual > limit) - (actual < limit)
        if type(value) is float and isfinite(float(actual)) and abs(Fraction(actual) - Fraction(limit)) <= ulp(float(actual)):
            order = 0
        return {"<=": le, ">=": ge, "<": lt, ">": gt, "==": eq, "!=": ne}[operator](order, 0)

    if op == "in":
        if not isinstance(expected, (list, tuple)) or len(expected) != 2:
            return "UNASSESSED"
        low, high = map(numeric_value, expected)
        if low is None or high is None or low > high:
            return "UNASSESSED"
        passed = compare(low, ">=") and compare(high, "<=")
    else:
        limit = numeric_value(expected)
        if limit is None or op not in ("<=", ">=", "<", ">", "==", "!="):
            return "UNASSESSED"
        passed = compare(limit, op)
    return "MET" if passed else "UNMET"


def _normal(number):
    with localcontext() as precision:
        precision.prec = max(precision.prec, len(number.as_tuple().digits))
        return number.normalize() if number else Decimal(0)


def physical_quantity(value, unit, kind=None):
    """Magnitude and physical scale consumed by a scalar worker."""
    parsed = unit_spec(unit, kind)
    number = numeric_value(value)
    if parsed is None or number is None:
        return None
    base = _registry().Quantity(Fraction(number), parsed[0]).to_base_units()
    magnitude, powers = base.to_tuple()
    return {"kind": parsed[1], "unit": {name: str(power) for name, power in sorted(powers)},
            "value": str(Fraction(magnitude))}


def canonical_quantity(value, unit, kind=None):
    """A scientific quantity additionally preserves the author's declared quantity kind."""
    physical = physical_quantity(value, unit, kind)
    if physical is not None and kind is not None:
        physical["quantity_kind"] = kind
    return physical


def worker_scalar(number):
    """Keep normal JSON numeric parameters and preserve exact argv for finer decimals."""
    if number == number.to_integral_value():
        return int(number)
    binary = float(number)
    return binary if Decimal(str(binary)) == number else str(_normal(number))


def json_decimal(text):
    """Retain the literal when a normal JSON float would change its scientific value."""
    number = float(text)
    return number if Decimal(str(number)) == Decimal(text) else text
