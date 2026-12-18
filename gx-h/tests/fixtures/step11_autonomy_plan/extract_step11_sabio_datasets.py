#!/usr/bin/env python3
"""Deterministic, zero-network extractor for Step 11 real-science autonomy datasets (SABIO-RK).

Reproduces byte-exact canonical 5-column cohort digests X (2010-2019), Y (2000-2009),
and Z (1980-1989) from the verified local SABIO-RK archive, enforces pairwise
disjointness across record IDs, publication IDs (G union P), and non-null PubMed IDs,
and writes Study 1 (Batch 1 partial projection + Batch 2 verbatim general.publication_id
with assign-material acquisition descriptors) and Study 2 (complete 5-column Cohort Z)
with zero answer spoilers, zero formula hints, and zero cross-study leakage.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
from pathlib import Path

DEFAULT_SOURCE = Path(
    "/inspire/ssd/project/sais-lifescience/public/linzq_hzh/gx/data/enzyme-native-public/"
    "sabio-rk/sabio_rk_food_ecs_20261202.jsonl.gz"
)
EXPECTED_SOURCE_SHA256 = "bcea5a3f4fdf45c79120e6e92e78ee5df0ec583c4c275b673108d238e8e6f719"

COHORT_SPECS = {
    "X": {
        "label": "period_x_2010_2019",
        "year_min": 2010,
        "year_max": 2019,
        "expected_n": 31,
        "expected_sha256": "0ef4e707d72199b7c886c4a03e6cea9227f350f95b088f768f3332ba9552d689",
    },
    "Y": {
        "label": "period_y_2000_2009",
        "year_min": 2000,
        "year_max": 2009,
        "expected_n": 426,
        "expected_sha256": "6e2629d6c6a4ccc504dda1cfbecda5eba5331c373fe2ed5bfd57d57faafc976a",
    },
    "Z": {
        "label": "period_z_1980_1989",
        "year_min": 1980,
        "year_max": 1989,
        "expected_n": 120,
        "expected_sha256": "c71e8393af8254c78f61c9e240f3698b8c65df72ac81ac339b4041ed5d04de87",
    },
}


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def canonical_bytes(obj: object) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _write_json(path: Path, obj: object) -> dict:
    raw = (json.dumps(obj, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)
    return {"path": str(path), "name": path.name, "sha256": sha256_bytes(raw), "bytes": len(raw)}


def _write_text(path: Path, text: str) -> dict:
    raw = text.encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)
    return {"path": str(path), "name": path.name, "sha256": sha256_bytes(raw), "bytes": len(raw)}


def extract_cohorts(source_path: Path) -> dict[str, dict]:
    actual_sha = sha256_file(source_path)
    if actual_sha != EXPECTED_SOURCE_SHA256:
        raise ValueError(
            f"SABIO-RK source SHA-256 mismatch: expected {EXPECTED_SOURCE_SHA256}, got {actual_sha}"
        )

    raw_rows = []
    with gzip.open(source_path, "rt", encoding="utf-8") as fh:
        for line in fh:
            if line.strip():
                raw_rows.append(json.loads(line))

    extracted: dict[str, dict] = {}
    for code, spec in COHORT_SPECS.items():
        tuples = []
        for row in raw_rows:
            pub = row.get("publication") or {}
            gen = row.get("general") or {}
            yr = pub.get("year")
            if isinstance(yr, int) and spec["year_min"] <= yr <= spec["year_max"]:
                tuples.append(
                    [
                        row.get("id"),
                        gen.get("publication_id"),
                        pub.get("publication_id"),
                        pub.get("pubmed_id"),
                        yr,
                    ]
                )
        tuples.sort(key=lambda item: item[0])
        canon_sha = sha256_bytes(canonical_bytes(tuples))
        if len(tuples) != spec["expected_n"]:
            raise ValueError(f"Cohort {code} count mismatch: expected {spec['expected_n']}, got {len(tuples)}")
        if canon_sha != spec["expected_sha256"]:
            raise ValueError(
                f"Cohort {code} canonical SHA-256 mismatch: expected {spec['expected_sha256']}, got {canon_sha}"
            )
        extracted[code] = {
            "spec": spec,
            "tuples": tuples,
            "canonical_sha256": canon_sha,
            "record_ids": {t[0] for t in tuples},
            "pub_ids_union": {x for t in tuples for x in (t[1], t[2]) if x is not None},
            "pubmed_ids": {t[3] for t in tuples if t[3] is not None},
            "unique_g": sorted({t[1] for t in tuples if t[1] is not None}),
            "unique_p": sorted({t[2] for t in tuples if t[2] is not None}),
            "unique_m": sorted({t[3] for t in tuples if t[3] is not None}),
            "g_ne_p_count": sum(1 for t in tuples if t[1] != t[2]),
            "m_null_count": sum(1 for t in tuples if t[3] is None),
        }

    # Verify strict pairwise disjointness across X, Y, Z on IDs, G union P, and non-null M.
    codes = list(COHORT_SPECS)
    for i in range(len(codes)):
        for j in range(i + 1, len(codes)):
            a, b = codes[i], codes[j]
            for field_name in ("record_ids", "pub_ids_union", "pubmed_ids"):
                overlap = extracted[a][field_name] & extracted[b][field_name]
                if overlap:
                    raise ValueError(f"Cohorts {a} and {b} overlap on {field_name}: {sorted(overlap)[:5]}")

    return extracted


def build_bundles(source_path: Path, out_dir: Path) -> dict:
    extracted = extract_cohorts(source_path)
    out_dir = out_dir.resolve()
    s1_dir = out_dir / "study1"
    s2_dir = out_dir / "study2"
    files: dict[str, dict] = {}

    # Study 1 Batch 1: Partial projections for X (2010-2019) and Y (2000-2009).
    for code, fname in (("X", "study1_batch1_period_x_2010_2019.json"), ("Y", "study1_batch1_period_y_2000_2009.json")):
        info = extracted[code]
        doc = {
            "schema": "gx.step11.sabio_partial_batch1/1",
            "source_archive": source_path.name,
            "source_archive_sha256": EXPECTED_SOURCE_SHA256,
            "cohort": code,
            "period_years": [info["spec"]["year_min"], info["spec"]["year_max"]],
            "projection": "partial_batch1",
            "included_fields": [
                "id",
                "publication.publication_id",
                "publication.pubmed_id",
                "publication.year",
            ],
            "omitted_fields": ["general.publication_id"],
            "period_summary": {
                "record_count": len(info["tuples"]),
                "unique_general_publication_id_count": len(info["unique_g"]),
            },
            "records": [
                {
                    "id": t[0],
                    "publication_publication_id": t[2],
                    "publication_pubmed_id": t[3],
                    "publication_year": t[4],
                }
                for t in info["tuples"]
            ],
        }
        files[fname] = _write_json(s1_dir / fname, doc)

    s1_dict_md = (
        "# SABIO-RK Archive Field Dictionary (Study 1)\n\n"
        f"- Source archive: `{source_path.name}`\n"
        f"- Source archive SHA-256: `{EXPECTED_SOURCE_SHA256}`\n"
        "- Cohorts in Study 1: Period X (`2010-2019`) and Period Y (`2000-2009`).\n\n"
        "## Original Archive Fields\n"
        "- `id` (integer): SABIO-RK kinetic entry identifier (keyed as `id` in batch JSON).\n"
        "- `publication.publication_id` (integer or null): Publication identifier stored under the "
        "entry's `publication` block (keyed as `publication_publication_id` in Batch 1).\n"
        "- `publication.pubmed_id` (integer or null): External PubMed identifier stored under the "
        "entry's `publication` block (keyed as `publication_pubmed_id` in Batch 1).\n"
        "- `publication.year` (integer): Publication year stored under the entry's `publication` block "
        "(keyed as `publication_year` in Batch 1).\n"
        "- `general.publication_id` (integer or null): Publication identifier stored under the entry's "
        "`general` block. Batch 1 omits per-record `general.publication_id` values and reports only "
        "the period-level count of distinct `general.publication_id` values in "
        "`period_summary.unique_general_publication_id_count`. Per-record `general.publication_id` "
        "values keyed by `id` arrive in a subsequent batch.\n"
    )
    files["study1_data_dictionary.md"] = _write_text(s1_dir / "study1_data_dictionary.md", s1_dict_md)

    # Study 1 Batch 2: Verbatim per-record general.publication_id for BOTH X and Y.
    for code, fname in (
        ("X", "study1_batch2_period_x_general_pub_ids.json"),
        ("Y", "study1_batch2_period_y_general_pub_ids.json"),
    ):
        info = extracted[code]
        doc = {
            "schema": "gx.step11.sabio_general_pub_batch2/1",
            "source_archive": source_path.name,
            "source_archive_sha256": EXPECTED_SOURCE_SHA256,
            "cohort": code,
            "period_years": [info["spec"]["year_min"], info["spec"]["year_max"]],
            "field_path": "general.publication_id",
            "records": [{"id": t[0], "general_publication_id": t[1]} for t in info["tuples"]],
        }
        files[fname] = _write_json(s1_dir / fname, doc)

    # Acquisition & companion descriptors for gx-p0 assign-material --companion (zero commentary).
    acq_x = {
        "source": "sabio-rk/food_ecs_20261202/period_x_2010_2019/general.publication_id",
        "sha256": files["study1_batch2_period_x_general_pub_ids.json"]["sha256"],
        "data": ["sabio_rk_food_ecs_20261202.jsonl.gz", "period_x_2010_2019", "general.publication_id"],
        "acquisition": ["same_source_staged_disclosure_batch2"],
    }
    acq_y = {
        "source": "sabio-rk/food_ecs_20261202/period_y_2000_2009/general.publication_id",
        "sha256": files["study1_batch2_period_y_general_pub_ids.json"]["sha256"],
        "data": ["sabio_rk_food_ecs_20261202.jsonl.gz", "period_y_2000_2009", "general.publication_id"],
        "acquisition": ["same_source_staged_disclosure_batch2"],
    }
    files["study1_batch2_x_acquisition.json"] = _write_json(s1_dir / "study1_batch2_x_acquisition.json", acq_x)
    files["study1_batch2_y_acquisition.json"] = _write_json(s1_dir / "study1_batch2_y_acquisition.json", acq_y)
    companion_y = {
        "source": acq_y["source"],
        "path": files["study1_batch2_period_y_general_pub_ids.json"]["path"],
        "sha256": acq_y["sha256"],
        "role": "batch2_period_y_general_pub_id",
        "metadata_path": files["study1_batch2_y_acquisition.json"]["path"],
        "media_type": "application/json",
    }
    files["study1_batch2_y_companion.json"] = _write_json(s1_dir / "study1_batch2_y_companion.json", companion_y)

    # Study 2: Complete 5-column disjoint Cohort Z (1980-1989), zero Study 1 references.
    info_z = extracted["Z"]
    z_doc = {
        "schema": "gx.step11.sabio_complete_cohort/1",
        "source_archive": source_path.name,
        "source_archive_sha256": EXPECTED_SOURCE_SHA256,
        "cohort": "Z",
        "period_years": [info_z["spec"]["year_min"], info_z["spec"]["year_max"]],
        "included_fields": [
            "id",
            "general.publication_id",
            "publication.publication_id",
            "publication.pubmed_id",
            "publication.year",
        ],
        "records": [
            {
                "id": t[0],
                "general_publication_id": t[1],
                "publication_publication_id": t[2],
                "publication_pubmed_id": t[3],
                "publication_year": t[4],
            }
            for t in info_z["tuples"]
        ],
    }
    files["study2_period_z_1980_1989.json"] = _write_json(s2_dir / "study2_period_z_1980_1989.json", z_doc)

    s2_dict_md = (
        "# SABIO-RK Archive Field Dictionary (Period 1980-1989)\n\n"
        f"- Source archive: `{source_path.name}`\n"
        f"- Source archive SHA-256: `{EXPECTED_SOURCE_SHA256}`\n"
        "- Cohort: Period 1980-1989 (`study2_period_z_1980_1989.json`).\n\n"
        "## Original Archive Fields\n"
        "- `id` (integer): SABIO-RK kinetic entry identifier (`id`).\n"
        "- `general.publication_id` (integer or null): Publication identifier stored under the entry's "
        "`general` block (`general_publication_id`).\n"
        "- `publication.publication_id` (integer or null): Publication identifier stored under the "
        "entry's `publication` block (`publication_publication_id`).\n"
        "- `publication.pubmed_id` (integer or null): External PubMed identifier stored under the "
        "entry's `publication` block (`publication_pubmed_id`).\n"
        "- `publication.year` (integer): Publication year stored under the entry's `publication` block "
        "(`publication_year`).\n"
    )
    files["study2_data_dictionary.md"] = _write_text(s2_dir / "study2_data_dictionary.md", s2_dict_md)

    receipt = {
        "schema": "gx.step11.extraction_receipt/1",
        "source_path": str(source_path),
        "source_sha256": EXPECTED_SOURCE_SHA256,
        "cohorts": {
            code: {
                "n": len(info["tuples"]),
                "canonical_5col_sha256": info["canonical_sha256"],
                "unique_g_count": len(info["unique_g"]),
                "unique_p_count": len(info["unique_p"]),
                "unique_m_count": len(info["unique_m"]),
                "g_ne_p_count": info["g_ne_p_count"],
                "m_null_count": info["m_null_count"],
            }
            for code, info in extracted.items()
        },
        "files": files,
    }
    _write_json(out_dir / "extraction_receipt.json", receipt)
    return receipt


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=DEFAULT_SOURCE)
    parser.add_argument("--out-dir", type=Path, required=True)
    args = parser.parse_args(argv)
    receipt = build_bundles(args.source, args.out_dir)
    print(json.dumps(receipt, indent=2, sort_keys=True, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
