"""Canonical identity for a supplied, directed, typed ring descriptor."""
import hashlib
import json


def _fields(value, required, optional=()):
    if not isinstance(value, dict) or not required <= value.keys() <= required.union(optional):
        raise ValueError(f"Expected fields {sorted(required)} with optional fields {sorted(optional)}")


def _text(value, name):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a nonempty string")
    return value


def _monomer(value):
    _fields(value, {"symbol", "stereochemistry"}, {"modifications"})
    marks = value.get("modifications", [])
    if not isinstance(marks, list):
        raise ValueError("modifications must be an array")
    return (_text(value["symbol"], "symbol"), _text(value["stereochemistry"], "stereochemistry"),
            tuple(sorted(_text(mark, "modification") for mark in marks)))


def _least_rotation(sequence):
    """Find the lexicographically least directed rotation in linear time."""
    size = len(sequence)
    doubled = sequence + sequence
    left, right, offset = 0, 1, 0
    while max(left, right) < size and offset < size:
        first, second = doubled[left + offset], doubled[right + offset]
        if first == second:
            offset += 1
            continue
        # A difference after an equal prefix eliminates that candidate and
        # every start through its differing position.
        if first > second:
            left += offset + 1
            if left == right:
                left += 1
        else:
            right += offset + 1
            if right == left:
                right += 1
        offset = 0
    start = min(left, right)
    return doubled[start:start + size]


def _endpoints(value, size):
    if not isinstance(value, list) or len(value) != 2:
        raise ValueError("side_chain needs exactly two endpoints")
    sites = {}
    for endpoint in value:
        _fields(endpoint, {"position", "site"}, {"stereochemistry"})
        position = endpoint["position"]
        if type(position) is not int or not 1 <= position <= size:
            raise ValueError("Endpoint position must be a 1-based integer within the member")
        site = _text(endpoint["site"], "site")
        key = (position, site)
        if key in sites:
            raise ValueError("The two endpoint sites must be distinct")
        result = {"position": position, "site": site}
        if "stereochemistry" in endpoint:
            result["stereochemistry"] = _text(endpoint["stereochemistry"], "endpoint stereochemistry")
        sites[key] = result
    return [sites[key] for key in sorted(sites)]


def canonical_member(member):
    """Return the SHA-256 key and normalized descriptor, preserving direction and typed labels.

    Optional modifications form a multiset. A head_tail closure permits rotation
    of the entire labeled record. A side_chain closure retains the supplied
    origin and treats the two site-specific endpoints as an unordered pair.
    Supplied bond classes and endpoint states are preserved verbatim.
    """
    _fields(member, {"monomers", "closure"})
    if not isinstance(member["monomers"], list) or not member["monomers"]:
        raise ValueError("monomers must be a nonempty array")
    sequence = [_monomer(item) for item in member["monomers"]]
    closure = member["closure"]
    _fields(closure, {"kind"}, {"endpoints", "bond_class"})
    if closure["kind"] == "head_tail":
        _fields(closure, {"kind"}, {"bond_class"})
        sequence = _least_rotation(sequence)
        normalized = {"kind": "head_tail"}
    elif closure["kind"] == "side_chain":
        normalized = {"kind": "side_chain", "endpoints": _endpoints(closure.get("endpoints"), len(sequence))}
    else:
        raise ValueError("Unknown closure kind")
    if "bond_class" in closure:
        normalized["bond_class"] = _text(closure["bond_class"], "bond_class")
    canonical = {"monomers": [{"symbol": symbol, "stereochemistry": state, "modifications": list(marks)}
                              for symbol, state, marks in sequence], "closure": normalized}
    payload = json.dumps(canonical, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest(), canonical
