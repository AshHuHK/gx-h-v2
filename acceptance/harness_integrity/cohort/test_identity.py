"""Identity of supplied, artificial directed-ring records."""
from copy import deepcopy
from itertools import product
import unittest

from adapters.scientific.cohort_identity import canonical_member


def record(symbols, closure=None):
    return {
        "monomers": [{"symbol": symbol, "stereochemistry": "state-0"} for symbol in symbols],
        "closure": {"kind": "head_tail"} if closure is None else closure,
    }


def side():
    return {"kind": "side_chain", "endpoints": [
        {"position": 1, "site": "port-blue"}, {"position": 3, "site": "port-amber"},
    ]}


class DirectedRingIdentity(unittest.TestCase):
    def test_rotations_agree_and_input_is_preserved(self):
        for length in range(1, 7):
            for labels in product(("tile-a", "tile-b"), repeat=length):
                before = record(labels)
                snapshot = deepcopy(before)
                key, canonical = canonical_member(before)
                expected = min(labels[i:] + labels[:i] for i in range(length))
                self.assertEqual(tuple(m["symbol"] for m in canonical["monomers"]), expected)
                self.assertEqual(before, snapshot)
                self.assertEqual(canonical_member(canonical), (key, canonical))
                for i in range(length):
                    self.assertEqual(canonical_member(record(labels[i:] + labels[:i])), (key, canonical))

    def test_direction_and_typed_attributes_distinguish_members(self):
        labels = ["tile-z", "tile-a", "tile-q"]
        base = record(labels)
        key, _ = canonical_member(base)
        self.assertNotEqual(key, canonical_member(record(labels[::-1]))[0])
        for field, change in (("stereochemistry", "state-1"), ("symbol", "tile-Z"), ("modifications", ["mark-1"])):
            changed = deepcopy(base)
            changed["monomers"][0][field] = change
            self.assertNotEqual(key, canonical_member(changed)[0])
        marked = deepcopy(base)
        marked["monomers"][1]["modifications"] = ["mark-b", "mark-a", "mark-a"]
        reordered = deepcopy(marked)
        reordered["monomers"][1]["modifications"].reverse()
        self.assertEqual(canonical_member(marked), canonical_member(reordered))
        reordered["monomers"][1]["modifications"].remove("mark-a")
        self.assertNotEqual(canonical_member(marked)[0], canonical_member(reordered)[0])

    def test_side_endpoints_are_unsigned_with_anchored_positions(self):
        labels = ["tile-z", "tile-a", "tile-q", "tile-n"]
        member = record(labels, side())
        result = canonical_member(member)
        swapped = deepcopy(member)
        swapped["closure"]["endpoints"].reverse()
        self.assertEqual(result, canonical_member(swapped))
        self.assertEqual(labels, [m["symbol"] for m in result[1]["monomers"]])
        self.assertNotEqual(result[0], canonical_member(record(labels))[0])
        for field, value in (("site", "port-new"), ("position", 2)):
            changed = deepcopy(member)
            changed["closure"]["endpoints"][0][field] = value
            self.assertNotEqual(result[0], canonical_member(changed)[0])
        shifted = record(labels[1:] + labels[:1], side())
        for endpoint in shifted["closure"]["endpoints"]:
            endpoint["position"] = (endpoint["position"] - 2) % len(labels) + 1
        self.assertNotEqual(result[0], canonical_member(shifted)[0])

    def test_bond_class_retains_archived_keys_when_omitted(self):
        labels = ["tile-z", "tile-a", "tile-q"]
        # Literal keys from the archive format at fc8c4f9.
        for closure, historical in (
                ({"kind": "head_tail"}, "8c286d22c8647b257630d12a7b964c2eb60460922f2f6b5703bd7cc1757b2950"),
                (side(), "016aa55868e728b06e8ee2717263bdb07627688682bd07c224f83f79083e7ff4")):
            key, archived = canonical_member(record(labels, closure))
            self.assertEqual(key, historical)
            self.assertNotIn("bond_class", archived["closure"])
            keys = {key}
            for bond in ("join-red", "join-Red", " join-red "):
                tagged = record(labels, dict(closure, bond_class=bond))
                result = canonical_member(tagged)
                self.assertEqual(result[1]["closure"]["bond_class"], bond)
                self.assertEqual(canonical_member(result[1]), result)
                self.assertNotIn(result[0], keys)
                keys.add(result[0])
                if closure["kind"] == "head_tail":
                    self.assertEqual(canonical_member(record(labels[1:] + labels[:1], tagged["closure"])), result)
            for invalid in ("", " ", None, False):
                with self.assertRaises(ValueError):
                    canonical_member(record(labels, dict(closure, bond_class=invalid)))

    def test_endpoint_state_stays_with_its_own_site(self):
        labels = ["tile-z", "tile-a", "tile-q"]
        original = side()
        variants = [original]
        for states in (("state-p", None), (None, "state-p"), ("state-p", "state-q"), ("state-q", "state-p")):
            closure = side()
            for endpoint, state in zip(closure["endpoints"], states):
                if state is not None:
                    endpoint["stereochemistry"] = state
            variants.append(closure)
        keys = set()
        for closure in variants:
            result = canonical_member(record(labels, closure))
            self.assertEqual(result[1]["closure"], closure)
            self.assertEqual(canonical_member(result[1]), result)
            self.assertNotIn(result[0], keys)
            keys.add(result[0])
            swapped = deepcopy(closure)
            swapped["endpoints"].reverse()
            self.assertEqual(canonical_member(record(labels, swapped)), result)
        for field in ("", " ", None, 0):
            invalid = side()
            invalid["endpoints"][0]["stereochemistry"] = field
            with self.assertRaises(ValueError):
                canonical_member(record(labels, invalid))
        # Different state labels still describe one physical site here.
        invalid = side()
        invalid["endpoints"][1] = {**invalid["endpoints"][0], "stereochemistry": "state-q"}
        with self.assertRaises(ValueError):
            canonical_member(record(labels, invalid))

    def test_unsupported_or_ambiguous_input_fails(self):
        head = record(["tile-a", "tile-b", "tile-c"])
        invalid = [None, [], {**head, "color": "lost"}, {**head, "monomers": []},
                   {**head, "closure": {"kind": "other"}},
                   {**head, "closure": {"kind": "head_tail", "endpoints": []}}]
        for change in ({"symbol": " "}, {"stereochemistry": None}, {"modifications": "mark"},
                       {"modifications": [""]}, {"lost_field": "x"}):
            item = deepcopy(head)
            item["monomers"][1].update(change)
            invalid.append(item)
        for position in (0, 4, True, "1"):
            closure = side()
            closure["endpoints"][0]["position"] = position
            invalid.append(record(["tile-a", "tile-b", "tile-c"], closure))
        for endpoints in ([], [{"site": "port-red", "position": 1}] * 2):
            invalid.append({**head, "closure": {"kind": "side_chain", "endpoints": endpoints}})
        for value in invalid:
            with self.subTest(value=value), self.assertRaises(ValueError):
                canonical_member(value)


if __name__ == "__main__":
    unittest.main()
