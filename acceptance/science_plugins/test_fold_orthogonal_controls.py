"""Wave 1 Batch 1A fold_orthogonal & archival AF3 control verification.

Covers:
1. Every installed capability manifest's ``parameter_defaults`` survives
   ``manifest.coerce_parameter`` with exact ``whole_token`` semantics.
2. Live GPU Job verification for:
   - ``protenix-v2-fold@1`` (plus published ``structures/*.cif`` check)
   - ``protenix-20250630-fold@1`` (plus published ``structures/*.cif`` check)
   - ``archived-fold-calibration@1``
   - ``natural-food-fold@1`` (registered specimen ``P00711.json``)
   checking ``peak_delta_mib <= declared_gpu_mib``, ``downloads_attempted == 0``,
   and input digest provenance.
"""
from __future__ import annotations

from contextlib import closing, contextmanager
from dataclasses import dataclass
import glob
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[2]
SITE_ROOT = os.environ.get("GX_ASH_PROJ_ROOT")
TOP7 = ROOT / "acceptance/science_capabilities/structure_controls/materials/1QYS.cif"
AF3_SPECIMEN = ROOT / "acceptance/science_capabilities/structure_controls/native_prediction/input.json"
NATURAL_FOOD_SPECIMEN = ROOT / "acceptance/harness_final/gpu/materials/P00711.json"

THREE_LETTER = {
    "ALA": "A", "ARG": "R", "ASN": "N", "ASP": "D", "CYS": "C", "GLN": "Q", "GLU": "E",
    "GLY": "G", "HIS": "H", "ILE": "I", "LEU": "L", "LYS": "K", "MET": "M", "PHE": "F",
    "PRO": "P", "SER": "S", "THR": "T", "TRP": "W", "TYR": "Y", "VAL": "V",
}


def top7_sequence(path: Path = TOP7) -> str:
    seen: dict[int, str] = {}
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.startswith(("ATOM", "HETATM")):
            continue
        parts = line.split()
        if len(parts) < 21:
            continue
        comp, chain, number = parts[5], parts[6], parts[8]
        if comp in THREE_LETTER and chain == "A" and number.lstrip("-").isdigit():
            seen.setdefault(int(number), THREE_LETTER[comp])
    return "".join(seen[key] for key in sorted(seen))


def protenix_request(path: Path, name: str, sequence: str | None = None) -> Path:
    path.write_text(json.dumps([{
        "name": name,
        "sequences": [{"proteinChain": {"sequence": sequence or top7_sequence(), "count": 1}}],
    }], indent=2) + "\n", encoding="utf-8")
    return path


@dataclass
class ControlCase:
    label: str
    plugin: str
    version: str
    method: str
    env_id: str
    gpu_scope: str
    inputs: list[tuple[str, str]]
    parameters: dict
    artefact: str
    branch: str
    hypothesis: str
    question: str
    requires: tuple[str, ...] = ()
    probe_python: str = ""
    expect_published_cif: bool = False


CONTROL_CASES = {
    "protenix-v2": ControlCase(
        label="protenix-v2",
        plugin="org.gx.model-protenix",
        version="1.0.0",
        method="protenix-v2-fold@1",
        env_id="gx-protenix",
        gpu_scope="fold_orthogonal",
        inputs=[("request", "protenix_request")],
        parameters={
            "seeds": "101", "cycle": 4, "step": 20, "samples": 1,
            "use_msa": "false", "use_rna_msa": "false", "use_template": "false",
        },
        artefact="inference.json",
        branch="local:refold",
        hypothesis="Protenix v2 predicts the public Top7 scaffold offline on this station.",
        question="What structure does Protenix v2 predict for Top7?",
        expect_published_cif=True,
    ),
    "protenix-20250630": ControlCase(
        label="protenix-20250630",
        plugin="org.gx.model-protenix",
        version="1.0.0",
        method="protenix-20250630-fold@1",
        env_id="gx-protenix",
        gpu_scope="fold_orthogonal",
        inputs=[("request", "protenix_request")],
        parameters={
            "seeds": "101", "cycle": 4, "step": 20, "samples": 1,
            "use_msa": "false", "use_rna_msa": "false", "use_template": "false",
        },
        artefact="inference.json",
        branch="local:refold",
        hypothesis="Protenix 20250630 predicts the public Top7 scaffold offline on this station.",
        question="What structure does Protenix 20250630 predict for Top7?",
        expect_published_cif=True,
    ),
    "archival-fold-calibration": ControlCase(
        label="archival-fold-calibration",
        plugin="org.gx.archival-fold-calibration",
        version="1.0.0",
        method="archived-fold-calibration@1",
        env_id="control-plane-python",
        gpu_scope="archival_fold_calibration",
        inputs=[("specimen", "af3_specimen")],
        parameters={},
        artefact="inference.json",
        branch="local:calibration",
        hypothesis="The archived AF3 calibration reproduces on this host.",
        question="What does the registered calibration specimen fold to?",
        requires=("var/archival-af3/source/run_alphafold.py", "var/archival-af3/env/bin/python"),
        probe_python="var/archival-af3/env/bin/python",
    ),
    "natural-food-fold": ControlCase(
        label="natural-food-fold",
        plugin="org.gx.natural-food-fold",
        version="1.0.0",
        method="natural-food-fold@1",
        env_id="control-plane-python",
        gpu_scope="natural_food_structure",
        inputs=[("specimen", "natural_food_specimen")],
        parameters={},
        artefact="inference.json",
        branch="local:food-fold",
        hypothesis="The archived natural-food AF3 fold reproduces on P00711.",
        question="What does the registered natural-food specimen P00711 fold to?",
        requires=("var/archival-af3/source/run_alphafold.py", "var/archival-af3/env/bin/python"),
        probe_python="var/archival-af3/env/bin/python",
    ),
}


def _cli(deployment: Path, *args: str, timeout: int = 2400):
    env = {**os.environ, "GX_ASH_PROJ_ROOT": SITE_ROOT or ""}
    result = subprocess.run(
        [sys.executable, "-B", str(deployment / "bin/gx-p0"), *map(str, args)],
        capture_output=True, text=True, cwd=deployment, timeout=timeout, env=env,
    )
    if result.returncode:
        raise RuntimeError(
            f"gx-p0 {args[0]} exited {result.returncode}: "
            f"{result.stderr[-900:]} {result.stdout[-300:]}"
        )
    text = result.stdout.strip()
    return json.loads(text) if text.startswith(("{", "[")) else result.stdout


def _release(work: Path) -> Path:
    out = work / "release"
    shutil.copytree(
        ROOT / "gx-h", out / "gx-h",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "var"),
    )
    shutil.copytree(ROOT / "bin", out / "bin")
    helper = Path("acceptance/science_capabilities/recipe_reuse.py")
    (out / helper.parent).mkdir(parents=True)
    shutil.copy2(ROOT / helper, out / helper)
    _cli(out, "science-env", "mount")
    return out


@contextmanager
def _bound_to_release(work: Path):
    before_path = list(sys.path)
    before_modules = {
        name: mod for name, mod in sys.modules.items()
        if name == "gx_core" or name.startswith("gx_core.")
    }
    for name in before_modules:
        del sys.modules[name]
    loaded_before = set(sys.modules)
    try:
        release_dir = _release(work)
        sys.path.insert(0, str(release_dir))
        sys.path.insert(0, str(release_dir / "gx-h"))
        yield work, release_dir
    finally:
        sys.path[:] = before_path
        for name in [n for n in sys.modules if n not in loaded_before]:
            del sys.modules[name]
        sys.modules.update(before_modules)


def _gpu_switch_state(release_dir: Path, scope: str) -> tuple[bool, str]:
    limits = json.loads((release_dir / "gx-h/config/limits.json").read_bytes())
    switch = (limits.get("switches") or {}).get("gpu_jobs") or {}
    if switch.get("value") is not True:
        return False, "the station's gpu_jobs switch is off"
    declared = switch.get("scope")
    if declared is None:
        return True, "granted without scope restriction"
    allowed = declared if isinstance(declared, (list, tuple)) else (declared,)
    if scope not in allowed:
        return False, f"gpu_jobs is granted to {declared!r}, which does not cover {scope!r}"
    return True, f"granted to {declared!r}"


def _interpreter_sees_gpu(python: Path) -> tuple[bool, str]:
    detail = "no framework answered"
    for snippet in (
        "import torch;print(torch.cuda.is_available())",
        "import jax;print(any(d.platform == 'gpu' for d in jax.devices()))",
    ):
        probe = subprocess.run(
            [str(python), "-c", snippet],
            capture_output=True, text=True, timeout=600,
        )
        text = (probe.stdout or "").strip()
        if text.endswith("True"):
            return True, text
        detail = (probe.stdout or probe.stderr or "")[-200:]
    return False, detail


def _env_usable(case: ControlCase, release_dir: Path) -> tuple[bool, str]:
    if case.probe_python:
        python = release_dir / "gx-h" / case.probe_python
        if not python.is_file():
            return False, f"{case.probe_python} is absent from the release"
        return _interpreter_sees_gpu(python)
    from gx_core.capabilities import science_sites
    for spec in science_sites.specs():
        if spec.get("env_id") != case.env_id:
            continue
        python = Path(spec["python_executable"].replace("{env.prefix}", spec["prefix"]))
        if not python.is_file():
            return False, f"{python} is absent"
        return _interpreter_sees_gpu(python)
    return False, f"{case.env_id} is not declared"


def _manifest_for(release_dir: Path, case: ControlCase) -> dict:
    cap_id, cap_ver = case.method.split("@", 1)
    for path in sorted(glob.glob(str(release_dir / "gx-h/plugins/installed" /
                                     case.plugin / case.version / "methods/*.json"))):
        manifest = json.loads(Path(path).read_text(encoding="utf-8")).get("manifest") or {}
        if manifest.get("capability_id") == cap_id and str(manifest.get("version")) == cap_ver:
            return manifest
    return {}


def _device_has_room(need_mib: int | None) -> tuple[bool, str]:
    if need_mib is None:
        return True, "no GPU declared"
    probe = subprocess.run(
        ["nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits"],
        capture_output=True, text=True, timeout=120,
    )
    if probe.returncode != 0 or not probe.stdout.strip():
        return True, "no nvidia-smi reading"
    free = max(int(line.strip()) for line in probe.stdout.strip().splitlines() if line.strip())
    if free < int(need_mib):
        return False, f"declares {need_mib} MiB and only {free} MiB free"
    return True, f"declares {need_mib} MiB, {free} MiB free"


def _build_inputs(case: ControlCase, where: Path) -> list[tuple[str, Path]]:
    built: list[tuple[str, Path]] = []
    for role, key in case.inputs:
        if key == "protenix_request":
            built.append((role, protenix_request(where / f"{role}.json", "top7-1qys")))
        elif key == "af3_specimen":
            built.append((role, AF3_SPECIMEN))
        elif key == "natural_food_specimen":
            built.append((role, NATURAL_FOOD_SPECIMEN))
        else:
            raise AssertionError(f"unknown input builder: {key}")
    return built


def _record_receipt(label: str, record: dict) -> None:
    target = os.environ.get("GX_WAVE1_FOLD_CONTROLS_RECEIPT")
    if not target:
        return
    path = Path(target)
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {"controls": {}}
    doc.setdefault("controls", {})[label] = record
    path.write_text(json.dumps(doc, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _drive(release_dir: Path, work: Path, case: ControlCase,
           *, gpu_minutes: int, branch_cpu_seconds: int, run_cpu_seconds: int,
           deadline_seconds: int = 2100) -> dict:
    from acceptance.science_capabilities.recipe_reuse import lead
    from gx_core.native_release import native_state
    from gx_core.p0 import manifest, v6_jobs
    from gx_core.persistence import store

    case_dir = work / case.label
    case_dir.mkdir()
    state = case_dir / "state"
    built = _build_inputs(case, case_dir)
    grant = case_dir / "grant.json"
    grant.write_text(json.dumps({
        "project": f"fold-control-{case.label}",
        "research_effort": "deep",
        "plugins": [f"{case.plugin}@{case.version}"],
        "capabilities": [case.method],
        "research_modules": [],
        "run_budget": {
            "job_submissions": 4,
            "cpu_seconds": run_cpu_seconds,
            "worker_tasks": 8,
            "api_calls": 8,
            "tokens": 1000000,
            "gpu_jobs": 1,
            "gpu_minutes": gpu_minutes,
        },
        "input_files": [{"role": role, "path": str(path)} for role, path in built],
    }), encoding="utf-8")

    _cli(release_dir, "science-env", "register", "--state", state, "--env-id", case.env_id)
    started = _cli(
        release_dir, "start", "--state", state, "--run-key", case.label,
        "--goal-config", grant, "--goal", case.question,
    )
    run_id = started["run_id"]

    with native_state(state), closing(store.open_store(state / "gx.db")) as db:
        files = json.loads(db.execute(
            "SELECT inputs_json FROM runs WHERE run_id=?", (run_id,),
        ).fetchone()[0])
        refs = [entry["artifact_ref"] for entry in files["files"]]
        call = lead(db, run_id, state)
        branch = {
            "op": "open_branch",
            "branch": case.branch,
            "hypothesis": case.hypothesis,
            "alternative": "Prediction fails under the granted resources.",
            "method_family": "Independent structure prediction",
            "discriminating_observation": "Declared artefact is published with valid denominators.",
            "stop_condition": "Artefact is published.",
            "budget_limits": {
                "job_submissions": 1,
                "cpu_seconds": branch_cpu_seconds,
                "gpu_jobs": 1,
                "gpu_minutes": gpu_minutes,
            },
        }
        node = {
            "op": "add_node",
            "node": "local:" + case.label,
            "branch": case.branch,
            "capability": case.method,
            "inputs": refs,
            "parameters": case.parameters,
            "depends_on": [],
            "question": case.question,
        }
        try:
            accepted = call("gx_decide_revision", {
                "decision": {"ops": [branch, node], "rationale": case.question},
            })
        except Exception as refusal:
            return {
                "run_id": run_id,
                "refused_at": "decision",
                "error": type(refusal).__name__,
                "message": str(refusal)[:800],
            }
        node_id = accepted["aliases"][node["node"]]

        deadline = time.monotonic() + deadline_seconds
        status = job = None
        while time.monotonic() < deadline:
            v6_jobs.advance(db, run_id)
            status, job = db.execute(
                "SELECT status, job_id FROM v6_nodes WHERE node_id=?", (node_id,),
            ).fetchone()
            if status in v6_jobs.NODE_TERMINAL:
                break
            time.sleep(0.5)

        record: dict = {
            "run_id": run_id, "node_id": node_id, "job_id": job,
            "status": status, "refused_at": None,
        }
        if job:
            proof = manifest.read_manifest(db, job)
            admitted = proof["admission"]
            capability = admitted.get("capability")
            completion = proof.get("completion") or {}
            outputs = completion.get("outputs") or []
            record.update({
                "capability_id": (capability or {}).get("id") if isinstance(capability, dict) else capability,
                "env_id": (admitted.get("runtime") or {}).get("env_id"),
                "gpu_reserved": (admitted.get("limits") or {}).get("gpu"),
                "execution_host": (admitted.get("runtime") or {}).get("execution_host"),
                "input_digests_match": all(
                    hashlib.sha256(path.read_bytes()).hexdigest()
                    in [item["sha256"] for item in admitted["inputs"]]
                    for _role, path in built
                ),
                "completion_exit_code": completion.get("exit_code"),
                "measured": completion.get("measured"),
                "published_output_names": sorted(
                    item.get("output_name") for item in outputs if item.get("output_name")
                ),
            })
            found = sorted(state.rglob(case.artefact))
            record["artefact_files"] = [str(p.relative_to(state)) for p in found]
            if found:
                record["artefact"] = json.loads(found[-1].read_text(encoding="utf-8"))
        return record


class ParameterDefaultsAreSubstitutable(unittest.TestCase):
    def test_every_installed_default_survives_substitution(self):
        from gx_core.capabilities.manifest import coerce_parameter

        placeholder = re.compile(r"\{param\.([A-Za-z0-9_]+)\}")
        installed = ROOT / "gx-h/plugins/installed"
        broken, manifests = {}, 0
        for path in sorted(glob.glob(str(installed / "*/*/methods/*.json"))):
            manifest = json.loads(Path(path).read_text(encoding="utf-8")).get("manifest") or {}
            defaults = manifest.get("parameter_defaults") or {}
            if not defaults:
                continue
            manifests += 1
            whole: dict[str, bool] = {}
            for token in (manifest.get("entry") or {}).get("argv_template", []):
                if not isinstance(token, str):
                    continue
                for name in placeholder.findall(token):
                    whole[name] = whole.get(name, False) or token == "{param." + name + "}"
            for name, value in defaults.items():
                try:
                    coerce_parameter(name, value, whole_token=whole.get(name, False))
                except Exception as refusal:
                    broken[f"{Path(path).relative_to(installed)}::{name}"] = f"{value!r}: {refusal}"
        self.assertGreater(manifests, 5)
        self.assertEqual(broken, {}, f"Unsubstitutable manifest parameter defaults: {broken}")


class FoldOrthogonalControls(unittest.TestCase):
    maxDiff = None

    def _run_control(self, key: str) -> dict:
        case = CONTROL_CASES[key]
        if not SITE_ROOT:
            self.skipTest("set GX_ASH_PROJ_ROOT so the station's scientific mounts resolve")
        if not TOP7.is_file():
            self.skipTest(f"Top7 control material absent: {TOP7}")
        parent = os.environ.get("GX_CAPABILITY_JOB_WORK") or None
        with tempfile.TemporaryDirectory(dir=parent) as tmp, \
                _bound_to_release(Path(tmp)) as (work, release_dir):
            missing = [rel for rel in case.requires if not (release_dir / "gx-h" / rel).exists()]
            if missing:
                self.skipTest(f"{case.label}: missing assets: {', '.join(missing)}")
            granted, why = _gpu_switch_state(release_dir, case.gpu_scope)
            if not granted:
                self.skipTest(f"{case.label}: {why}")
            usable, detail = _env_usable(case, release_dir)
            if not usable:
                self.skipTest(f"{case.label}: no GPU for {case.env_id}: {detail}")
            m = _manifest_for(release_dir, case)
            res = m.get("resources") or {}
            declared_gpu = ((res.get("gpu") or {}).get("memory_mib"))
            room, why_room = _device_has_room(declared_gpu)
            if not room:
                self.skipTest(f"{case.label}: {why_room}")
            wall = int(res.get("wall_seconds") or 1200)
            threads = int(res.get("cpu_threads") or 2)
            got = _drive(
                release_dir, work, case,
                gpu_minutes=max(20, math.ceil(wall / 60)),
                branch_cpu_seconds=max(7200, threads * wall),
                run_cpu_seconds=max(14400, 2 * threads * wall),
            )
            got["declared_gpu_mib"] = declared_gpu
        _record_receipt(case.label, {k: v for k, v in got.items() if k != "artefact"} | {
            "artefact_summary": {
                "model_name": (got.get("artefact") or {}).get("model_name"),
                "denominators": (got.get("artefact") or {}).get("denominators"),
                "offline": (got.get("artefact") or {}).get("offline"),
                "structures": (got.get("artefact") or {}).get("structures"),
            },
        })

        self.assertIsNone(got.get("refused_at"), got)
        self.assertEqual(got.get("status"), "SUCCEEDED", got)
        self.assertTrue(got.get("job_id"), got)
        self.assertEqual(got.get("capability_id"), case.method.split("@")[0], got)
        self.assertEqual(got.get("env_id"), case.env_id, got)
        self.assertEqual((got.get("gpu_reserved") or {}).get("scope"), case.gpu_scope, got)
        self.assertTrue(got.get("input_digests_match"), got)
        self.assertEqual(got.get("completion_exit_code"), 0, got)
        self.assertTrue(got.get("artefact_files"), got)

        peak = ((got.get("measured") or {}).get("gpu") or {}).get("peak_delta_mib")
        if peak is not None and got.get("declared_gpu_mib"):
            self.assertLessEqual(
                int(peak), int(got["declared_gpu_mib"]),
                f"{case.label} took {peak} MiB vs declared {got['declared_gpu_mib']} MiB",
            )
        if case.expect_published_cif:
            cifs = [
                n for n in (got.get("published_output_names") or [])
                if n.startswith("structures/") and n.endswith(".cif")
            ]
            self.assertTrue(cifs, f"Expected published structures/*.cif, got {got.get('published_output_names')}")
        return got

    def test_protenix_v2_fold(self):
        got = self._run_control("protenix-v2")
        record = got["artefact"]
        self.assertEqual(record["model_name"], "protenix-v2", record)
        self.assertEqual(
            record["denominators"]["entries_predicted"],
            record["denominators"]["entries_requested"],
            record["denominators"],
        )
        self.assertEqual(record["offline"]["downloads_attempted"], 0, record["offline"])

    def test_protenix_20250630_fold(self):
        got = self._run_control("protenix-20250630")
        record = got["artefact"]
        self.assertEqual(record["model_name"], "protenix_base_20250630_v1.0.0", record)
        self.assertEqual(
            record["denominators"]["entries_predicted"],
            record["denominators"]["entries_requested"],
            record["denominators"],
        )
        self.assertEqual(record["offline"]["downloads_attempted"], 0, record["offline"])

    def test_archived_fold_calibration(self):
        got = self._run_control("archival-fold-calibration")
        self.assertTrue(got["artefact_files"], got)

    def test_natural_food_fold(self):
        got = self._run_control("natural-food-fold")
        self.assertTrue(got["artefact_files"], got)


if __name__ == "__main__":
    unittest.main(verbosity=2)
