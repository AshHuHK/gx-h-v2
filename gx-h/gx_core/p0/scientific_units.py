"""Pinned physical-unit definitions for scalar worker inputs and scientific readings."""
from decimal import Decimal, InvalidOperation, localcontext
from fractions import Fraction
from functools import lru_cache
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
        interval = (str(unit).startswith("delta_") or symbol in {"ΔK", "delta_K"}
                    or kind == "temperature_difference")
        if interval and str(unit) in {"degree_Celsius", "degree_Fahrenheit"}:
            unit = _registry().parse_units("delta_" + str(unit))
        category = "temperature_difference" if interval else "absolute_temperature"
    return unit, category


def unit_spec(symbol, kind=None):
    if not isinstance(symbol, str):
        return None
    try:
        return _unit(symbol.strip(), kind)
    except (PintError, ValueError, TypeError, ArithmeticError, TokenError, AssertionError):
        return None


def convert_value(value, source_unit, target_unit, *, quantity_kind=None):
    """Return a Decimal in the destination unit, or None for an unproven conversion."""
    left = unit_spec(source_unit, quantity_kind)
    right = unit_spec(target_unit, quantity_kind)
    number = numeric_value(value)
    if left is None or right is None or number is None or left[1] != right[1]:
        return None
    magnitude = Fraction(_registry().Quantity(Fraction(number), left[0]).to(right[0]).magnitude)
    # Worker argv and metric displays are decimal. Keep finite decimals exact
    # and round a repeating rational only at this representation boundary.
    numerator, denominator = Decimal(magnitude.numerator), Decimal(magnitude.denominator)
    with localcontext() as precision:
        precision.prec = max(50, len(numerator.as_tuple().digits) + magnitude.denominator.bit_length())
        return numerator / denominator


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
