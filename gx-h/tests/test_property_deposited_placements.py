"""Every deposited heavy atom of a closure residue is placed, whichever alternate its connection names."""
import unittest

from hypothesis import given, settings, strategies as st

from gx_struct_math import check_clashes_and_hotspots, parse_mmcif_text
from tests import test_faithful_structure_readings as deposited

# 1.3 angstrom from the receptor's backbone N and from nothing else; and a place far from every atom.
ON_RECEPTOR, AWAY = (20.5, 3.8, 1.0), (9.0, 9.0, 9.0)
SELECTED = "B"


def deposit(table, index, places):
    """Deposit the atom of one row once per alternate; a position of None keeps the original coordinates."""
    row = {column: values[index] for column, values in table.items()}
    for count, (alternate, position) in enumerate(places.items()):
        at = index
        if count:
            at = len(table["id"])
            for column, values in table.items():
                values.append(row[column])
            table["id"][at] = str(500 + at)
        table["label_alt_id"][at] = alternate or "."
        if position:
            table["Cartn_x"][at], table["Cartn_y"][at], table["Cartn_z"][at] = map(str, position)


def clash_range(places):
    """The closure names alternate B of its end residue's C atom; `places` deposits that residue's O atom."""
    def atoms(table):
        table["label_alt_id"] = ["."] * len(table["id"])
        end, other = deposited.idx(table, 2, "C"), deposited.idx(table, 2, "O")
        deposit(table, end, {"A": None, SELECTED: None})
        deposit(table, other, places)
    text = deposited.fixture(atoms=atoms, links=lambda c: c.__setitem__("pdbx_ptnr1_label_alt_id", [SELECTED]))
    closure = deposited.report(text)
    result = check_clashes_and_hotspots(parse_mmcif_text(text), ligand_chain_id="P", receptor_chain_id="A",
                                        closure=closure, resolved_measurement=True)
    return (closure["verdict"], closure["endpoint_a"]["connection_altlocs"],
            result["cross_interface_severe_clash_count_range"], result["cross_interface_severe_clash_status"])


deposits = (st.dictionaries(st.sampled_from("ABC"), st.booleans(), min_size=1)
            | st.booleans().map(lambda on_receptor: {"": on_receptor}))


class DepositedPlacements(unittest.TestCase):
    def check(self, on_receptor):
        # The named alternate if deposited, else the shared site, else every alternate the atom was deposited under.
        possible = [on_receptor[alternate] for alternate in next(
            ([name] for name in (SELECTED, "") if name in on_receptor), sorted(on_receptor))]
        expected = [int(min(possible)), int(max(possible))]
        status = {(0, 0): "PASS", (1, 1): "FAIL", (0, 1): "UNASSESSED"}[tuple(expected)]
        observed = clash_range({alternate: ON_RECEPTOR if clash else AWAY for alternate, clash in on_receptor.items()})
        self.assertEqual(observed, ("PASS", [SELECTED], expected, status), on_receptor)

    @settings(max_examples=25, deadline=None, derandomize=True, database=None)
    @given(deposits.filter(lambda d: SELECTED in d or "" in d))
    def test_atom_deposited_under_the_named_alternate_or_a_shared_site_is_counted_there(self, on_receptor):
        self.check(on_receptor)

    # Open at e217d76: an atom deposited only under other alternates is left out, so its clash is not counted.
    @unittest.expectedFailure
    @settings(max_examples=25, deadline=None, derandomize=True, database=None)
    @given(deposits.filter(lambda d: SELECTED not in d and "" not in d))
    def test_atom_deposited_only_under_other_alternates_stays_possible_at_each_of_them(self, on_receptor):
        self.check(on_receptor)


if __name__ == "__main__":
    unittest.main()
