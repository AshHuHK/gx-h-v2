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

SIDECHAIN = ("CB", "OG")
SHARED, ELSEWHERE, APART, UNLOCATED = (0.0, 0.0, 0.0), (6.0, 7.0, 8.0), (4.0, 2.0, 3.0), ("?", "?", "?")
COLUMNS = ("group_PDB", "id", "type_symbol", "label_atom_id", "label_alt_id", "label_comp_id", "label_asym_id",
           "label_seq_id", "auth_asym_id", "auth_seq_id", "Cartn_x", "Cartn_y", "Cartn_z")


def serine(sidechain):
    """One serine of chain P; `sidechain` maps each side-chain atom to its (alternate, position) deposits."""
    rows = [("N", "", (1.0, 5.0, 1.0)), ("CA", "", (2.0, 4.0, 1.0)), ("C", "", (3.0, 5.0, 1.0)), ("O", "", (3.0, 6.0, 1.0))]
    rows += [(name, alternate, position) for name in SIDECHAIN for alternate, position in sidechain[name]]
    lines = ["data_serine", "loop_", *("_atom_site." + column for column in COLUMNS)]
    for serial, (name, alternate, (x, y, z)) in enumerate(rows, 1):
        lines.append(f"ATOM {serial} {name[0]} {name} {alternate or '.'} SER P 1 P 1 {x} {y} {z}")
    return "\n".join(lines) + "\n"


def placeholder_readings(sidechain):
    chain = parse_mmcif_text(serine(sidechain)).chains["P"]
    audit = check_clashes_and_hotspots(parse_mmcif_text(serine(sidechain)), ligand_chain_id="P")
    return ((chain.origin_unplaced_sidechain_atoms, chain.all_atom_assessable),
            (audit["origin_unplaced_sidechain_atoms"], audit["all_atom_assessable"], audit["all_atom_clash_status"]))


@st.composite
def shared_placements(draw):
    """One side-chain atom deposited at two places, one of them the other side-chain atom's only place."""
    twice, once = draw(st.permutations(SIDECHAIN))
    alternates = draw(st.sampled_from((("", ""), ("A", "B"))))  # one address deposited twice, or two alternates
    places = draw(st.permutations((SHARED, ELSEWHERE)))
    return {twice: list(zip(alternates, places)), once: [("", SHARED)]}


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

    @settings(max_examples=25, deadline=None, derandomize=True, database=None)
    @given(deposits.filter(lambda d: SELECTED not in d and "" not in d))
    def test_atom_deposited_only_under_other_alternates_stays_possible_at_each_of_them(self, on_receptor):
        self.check(on_receptor)


class DepositedPlaceholders(unittest.TestCase):
    @settings(max_examples=20, deadline=None, derandomize=True, database=None)
    @given(shared_placements())
    def test_an_atom_that_is_a_placeholder_under_some_deposited_choice_is_not_counted_as_placed(self, sidechain):
        self.assertEqual(placeholder_readings(sidechain), ((2, False), (2, False, "UNASSESSED")), sidechain)

    @settings(max_examples=10, deadline=None, derandomize=True, database=None)
    @given(st.permutations(SIDECHAIN), st.sampled_from(("AB", "ABC")))
    def test_alternates_of_one_atom_at_one_point_are_not_placeholders(self, atoms, alternates):
        twice, once = atoms
        sidechain = {twice: [(alternate, ELSEWHERE) for alternate in alternates], once: [("", APART)]}
        self.assertEqual(placeholder_readings(sidechain)[0], (0, True), sidechain)
        self.assertEqual(placeholder_readings(sidechain)[1][:2], (0, True), sidechain)

    @settings(max_examples=10, deadline=None, derandomize=True, database=None)
    @given(st.permutations(SIDECHAIN), st.permutations((SHARED, UNLOCATED)))
    def test_an_address_with_an_unlocated_copy_is_a_placeholder_and_no_count_goes_below_zero(self, atoms, copies):
        # One address deposited twice, one copy unlocated: that atom is not present. Its located copy is the other
        # atom's only place, so both are placeholders, and only the present one leaves the valid count: 1 - 1 = 0 of 2.
        twice, once = atoms
        sidechain = {twice: [("", place) for place in copies], once: [("", SHARED)]}
        chain = parse_mmcif_text(serine(sidechain)).chains["P"]
        self.assertEqual((chain.total_sidechain_heavy_atoms, chain.origin_unplaced_sidechain_atoms,
                          chain.valid_sidechain_heavy_atoms, chain.expected_sidechain_heavy_atoms,
                          chain.valid_sidechain_atom_fraction, chain.all_atom_assessable),
                         (1, 2, 0, 2, 0.0, False), sidechain)
        self.assertEqual(placeholder_readings(sidechain)[1], (2, False, "UNASSESSED"), sidechain)


TERMINAL = (5.0, 1.0, 7.0)


def with_terminal_oxt(text, place):
    """`text` with the serine's terminal OXT deposited once, at `place`."""
    return text + f"ATOM 99 O OXT . SER P 1 P 1 {place[0]} {place[1]} {place[2]}\n"


def chain_readings(text):
    chain = parse_mmcif_text(text).chains["P"]
    audit = check_clashes_and_hotspots(parse_mmcif_text(text), ligand_chain_id="P")
    return dict(total=chain.total_sidechain_heavy_atoms, origin=chain.origin_unplaced_sidechain_atoms,
                valid=chain.valid_sidechain_heavy_atoms, fraction=chain.valid_sidechain_atom_fraction,
                backbone_only=chain.backbone_only_non_gly_residues, assessable=chain.all_atom_assessable,
                clash=audit["all_atom_clash_status"])


class PlaceholdersDepositedTogether(unittest.TestCase):
    """Placeholders are atoms that can be deposited together at one point. A residue reduced to its backbone counts
    once. The terminal OXT is never a present side-chain atom, so it never leaves the valid count."""

    @settings(max_examples=10, deadline=None, derandomize=True, database=None)
    @given(st.sampled_from((("AB", 1), ("ABC", 1), ("ABC", 2))))
    def test_exclusive_alternates_at_each_others_points_are_not_placeholders(self, deposit):
        # Both side-chain atoms are deposited under every alternate, at points that are each other's under other
        # alternates (a side-chain flip with swapped coordinates). Under no alternate do the two share a point.
        alternates, shift = deposit
        points = (SHARED, ELSEWHERE, APART)[:len(alternates)]
        sidechain = {"CB": [(alternate, points[i]) for i, alternate in enumerate(alternates)],
                     "OG": [(alternate, points[(i + shift) % len(points)]) for i, alternate in enumerate(alternates)]}
        self.assertEqual(chain_readings(serine(sidechain)),
                         dict(total=2, origin=0, valid=2, fraction=1.0, backbone_only=0, assessable=True, clash="PASS"),
                         sidechain)

    @settings(max_examples=6, deadline=None, derandomize=True, database=None)
    @given(st.sampled_from("BC"))
    def test_atoms_deposited_under_one_alternate_at_one_point_are_placeholders(self, alternate):
        # Under alternate A each side-chain atom has its own point; under the other alternate both sit at one point.
        sidechain = {"CB": [("A", ELSEWHERE), (alternate, SHARED)], "OG": [("A", APART), (alternate, SHARED)]}
        self.assertEqual(chain_readings(serine(sidechain)),
                         dict(total=2, origin=2, valid=0, fraction=0.0, backbone_only=1, assessable=False,
                              clash="UNASSESSED"), sidechain)

    @settings(max_examples=12, deadline=None, derandomize=True, database=None)
    @given(st.tuples(*(st.sampled_from(((("", SHARED),), (("", SHARED), ("", UNLOCATED)), (("", UNLOCATED), ("", SHARED))))
                       for _ in SIDECHAIN)))
    def test_a_residue_reduced_to_its_backbone_is_counted_once(self, copies):
        # Every side-chain atom has a located copy at one shared point, with or without an unlocated copy at its
        # address. Whether the residue is found without a present side chain or with only placeholders, it is one.
        sidechain = dict(zip(SIDECHAIN, map(list, copies)))
        readings = chain_readings(serine(sidechain))
        self.assertEqual({key: readings[key] for key in ("origin", "valid", "fraction", "backbone_only", "assessable", "clash")},
                         dict(origin=2, valid=0, fraction=0.0, backbone_only=1, assessable=False, clash="UNASSESSED"),
                         sidechain)

    @settings(max_examples=16, deadline=None, derandomize=True, database=None)
    @given(st.sets(st.sampled_from(("CB", "OG", "OXT"))))
    def test_the_terminal_oxt_is_never_present_so_it_never_leaves_the_valid_count(self, at_shared):
        # CB, OG and the terminal OXT each sit at a point of their own or at one shared point. The atoms that share
        # the point are placeholders; of them only CB and OG are present side-chain atoms and leave the valid count.
        own = {"CB": ELSEWHERE, "OG": APART, "OXT": TERMINAL}
        place = {name: SHARED if name in at_shared else point for name, point in own.items()}
        text = with_terminal_oxt(serine({name: [("", place[name])] for name in SIDECHAIN}), place["OXT"])
        placeholders = at_shared if len(at_shared) > 1 else set()
        valid = len(set(SIDECHAIN) - placeholders)
        # All-atom clash assessment requires all expected side-chain atoms (both CB and OG) to be validly placed.
        all_complete = valid == 2 and not placeholders
        self.assertEqual(chain_readings(text),
                         dict(total=2, origin=len(placeholders), valid=valid, fraction=valid / 2,
                              backbone_only=int(len(placeholders) == 3), assessable=all_complete,
                              clash="PASS" if all_complete else "UNASSESSED"), sorted(at_shared))


if __name__ == "__main__":
    unittest.main()
