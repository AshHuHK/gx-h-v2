"""Shared Gemmi -> LigandMPNN/ProteinMPNN H800 CUDA featurizer (zero prody dependency, native PDB & mmCIF)."""
from __future__ import annotations

from pathlib import Path
import sys
from typing import Any

import gemmi
import numpy as np
import torch

AA_ORDER = "ACDEFGHIKLMNPQRSTVWYX"
AA_TO_INT = {a: i for i, a in enumerate(AA_ORDER)}
INT_TO_AA = {i: a for i, a in enumerate(AA_ORDER)}
_AA3_TO_1 = {
    "ALA": "A", "CYS": "C", "ASP": "D", "GLU": "E", "PHE": "F", "GLY": "G", "HIS": "H", "ILE": "I",
    "LYS": "K", "LEU": "L", "MET": "M", "ASN": "N", "PRO": "P", "GLN": "Q", "ARG": "R", "SER": "S",
    "THR": "T", "VAL": "V", "TRP": "W", "TYR": "Y", "MSE": "M", "HID": "H", "HIE": "H", "HIP": "H",
}


def parse_structure_for_mpnn(
    structure_path: Path,
    *,
    keep_chains: list[str] | None = None,
    device: str = "cuda",
) -> dict[str, Any]:
    """Parse PDB or mmCIF via Gemmi into exact tensors expected by LigandMPNN/ProteinMPNN."""
    st = gemmi.read_structure(str(structure_path))
    model = st[0]
    poly_chains = [ch for ch in model if len(ch.get_polymer()) > 0]
    if keep_chains:
        kset = set(keep_chains)
        sel_chains = [ch for ch in poly_chains if ch.name in kset]
    else:
        sel_chains = poly_chains
        kset = {ch.name for ch in sel_chains}
    if not sel_chains:
        raise ValueError(f"No polymer chains matching {keep_chains} found in {structure_path.name}")

    xs, masks, r_idxs, c_labels, seq_ints = [], [], [], [], []
    chain_letters: list[str] = []
    icodes: list[str] = []
    chain_order = [ch.name for ch in sel_chains]
    c_to_idx = {c: i for i, c in enumerate(chain_order)}

    for ch in sel_chains:
        poly = ch.get_polymer()
        for res in poly:
            ca = res.find_atom("CA", "*")
            if ca is None:
                continue
            coords = np.zeros((4, 3), dtype=np.float32)
            ok = 1
            for ai, aname in enumerate(("N", "CA", "C", "O")):
                at = res.find_atom(aname, "*")
                if at is None:
                    ok = 0
                else:
                    coords[ai] = (at.pos.x, at.pos.y, at.pos.z)
            info = gemmi.find_tabulated_residue(res.name)
            aa = info.one_letter_code.upper() if info.one_letter_code else "X"
            if len(aa) != 1 or aa not in AA_TO_INT:
                aa = _AA3_TO_1.get(res.name.upper(), "X")
            xs.append(coords)
            masks.append(ok)
            r_idxs.append(int(res.seqid.num))
            icodes.append(str(res.seqid.icode or "").strip())
            chain_letters.append(ch.name)
            c_labels.append(c_to_idx[ch.name])
            seq_ints.append(AA_TO_INT.get(aa, 20))

    # Extract non-polymer, non-water heavy ligand/cofactor atoms (matching data_utils.parse_PDB)
    y_coords, y_elems = [], []
    for ch in model:
        if keep_chains and ch.name not in kset and len(ch.get_polymer()) > 0:
            continue
        for res in ch.get_ligands():
            if res.is_water():
                continue
            for at in res:
                z = int(at.element.atomic_number)
                if z > 1:
                    y_coords.append((at.pos.x, at.pos.y, at.pos.z))
                    y_elems.append(z)
    if y_coords:
        Y = np.asarray(y_coords, dtype=np.float32)
        Y_t = np.asarray(y_elems, dtype=np.int32)
        Y_m = np.ones((len(y_coords),), dtype=np.int32)
    else:
        Y = np.zeros((1, 3), dtype=np.float32)
        Y_t = np.zeros((1,), dtype=np.int32)
        Y_m = np.zeros((1,), dtype=np.int32)

    X_arr = np.asarray(xs, dtype=np.float32)
    R_arr = np.asarray(r_idxs, dtype=np.int32)
    return {
        "X": torch.tensor(X_arr, device=device, dtype=torch.float32),
        "mask": torch.tensor(np.asarray(masks, dtype=np.int32), device=device, dtype=torch.int32),
        "Y": torch.tensor(Y, device=device, dtype=torch.float32),
        "Y_t": torch.tensor(Y_t, device=device, dtype=torch.int32),
        "Y_m": torch.tensor(Y_m, device=device, dtype=torch.int32),
        "R_idx": torch.tensor(R_arr, device=device, dtype=torch.int32),
        "chain_labels": torch.tensor(np.asarray(c_labels, dtype=np.int32), device=device, dtype=torch.int32),
        "S": torch.tensor(np.asarray(seq_ints, dtype=np.int32), device=device, dtype=torch.int32),
        "chain_letters": chain_letters,
        "icodes": icodes,
        "chain_order": chain_order,
    }


def featurize_mpnn(
    pdict: dict[str, Any],
    *,
    chain_mask: torch.Tensor,
    model_type: str,
    atom_context_num: int = 25,
    cutoff_for_score: float = 8.0,
) -> dict[str, Any]:
    """Build batched [1, L, ...] feature dict matching LigandMPNN's `data_utils.featurize`."""
    device = pdict["X"].device
    out: dict[str, Any] = {}
    if model_type == "ligand_mpnn":
        mask = pdict["mask"]
        Y, Y_t, Y_m = pdict["Y"], pdict["Y_t"], pdict["Y_m"]
        N, CA, C = pdict["X"][:, 0, :], pdict["X"][:, 1, :], pdict["X"][:, 2, :]
        b = CA - N
        c = C - CA
        a = torch.cross(b, c, dim=-1)
        CB = -0.58273431 * a + 0.56802827 * b - 0.54067466 * c + CA

        mask_CBY = mask[:, None] * Y_m[None, :]
        L2_AB = torch.sum((CB[:, None, :] - Y[None, :, :]) ** 2, -1)
        L2_AB = L2_AB * mask_CBY + (1 - mask_CBY) * 1000.0
        k_ctx = min(atom_context_num, Y.shape[0])
        nn_idx = torch.argsort(L2_AB, -1)[:, :k_ctx]
        D_XY = torch.sqrt(torch.gather(L2_AB, 1, nn_idx)[:, 0])

        Y_out = torch.zeros((CB.shape[0], atom_context_num, 3), dtype=torch.float32, device=device)
        Y_t_out = torch.zeros((CB.shape[0], atom_context_num), dtype=torch.int32, device=device)
        Y_m_out = torch.zeros((CB.shape[0], atom_context_num), dtype=torch.int32, device=device)
        Y_out[:, :k_ctx] = torch.gather(Y[None].repeat(CB.shape[0], 1, 1), 1, nn_idx[:, :, None].repeat(1, 1, 3))
        Y_t_out[:, :k_ctx] = torch.gather(Y_t[None].repeat(CB.shape[0], 1), 1, nn_idx)
        Y_m_out[:, :k_ctx] = torch.gather(Y_m[None].repeat(CB.shape[0], 1), 1, nn_idx)

        out["mask_XY"] = ((D_XY < cutoff_for_score) * mask * Y_m_out[:, 0])[None,]
        out["Y"] = Y_out[None,]
        out["Y_t"] = Y_t_out[None,]
        out["Y_m"] = Y_m_out[None,]

    # Monotonic R_idx handling insertion codes while keeping R_idx_original intact
    r_list = []
    cnt = 0
    prev = -100000
    for r in pdict["R_idx"].tolist():
        if prev == r:
            cnt += 1
        r_list.append(r + cnt)
        prev = r
    out["R_idx"] = torch.tensor(r_list, device=device, dtype=torch.int32)[None,]
    out["R_idx_original"] = pdict["R_idx"][None,]
    out["chain_labels"] = pdict["chain_labels"][None,]
    out["S"] = pdict["S"][None,]
    out["chain_mask"] = chain_mask[None,]
    out["mask"] = pdict["mask"][None,]
    out["X"] = pdict["X"][None,]
    return out


def load_mpnn_model(mpnn_dir: Path, ckpt_path: Path, *, model_type: str, device: str) -> tuple[Any, int]:
    if str(mpnn_dir) not in sys.path:
        sys.path.insert(0, str(mpnn_dir))
    from model_utils import ProteinMPNN

    ckpt = torch.load(str(ckpt_path), map_location=device, weights_only=False)
    k_neighbors = int(ckpt["num_edges"])
    atom_ctx = int(ckpt.get("atom_context_num", 25)) if model_type == "ligand_mpnn" else 1
    model = ProteinMPNN(
        node_features=128, edge_features=128, hidden_dim=128, num_encoder_layers=3, num_decoder_layers=3,
        k_neighbors=k_neighbors, device=device, atom_context_num=atom_ctx, model_type=model_type,
        ligand_mpnn_use_side_chain_context=False,
    ).to(device).eval()
    model.load_state_dict(ckpt["model_state_dict"])
    return model, atom_ctx
