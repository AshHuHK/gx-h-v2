"""Measure a reviewed local CPU package against independently supplied, versioned public fixtures."""
from contextlib import closing
from fractions import Fraction
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

from .. import config
from ..errors import GxError
from .catalog import Catalog, read_package
from .cli import _install_files
from .manifest import parse_manifest


def _number(value):
    return type(value) is int or (type(value) is float and math.isfinite(value))


def _fixtures(data):
    spec = json.loads(data)
    if not isinstance(spec, dict) or spec.get("schema") != "gx.plugin-fixtures/1":
        raise ValueError("Expected a gx.plugin-fixtures/1 document")
    from ..capabilities.manifest import parse_capability_version
    parse_capability_version(spec.get("capability"))
    cases = spec.get("cases")
    if not isinstance(cases, list) or not all(isinstance(case, dict) for case in cases):
        raise ValueError("Expected an array of reference cases")
    identifiers = set()
    for case in cases:
        name = case.get("id")
        if not isinstance(name, str) or not name.strip() or name in identifiers:
            raise ValueError("Each fixture needs a distinct nonempty id")
        identifiers.add(name)
        inputs = case.get("inputs")
        if not isinstance(inputs, dict) or not all(isinstance(path, str) and path for path in inputs.values()):
            raise ValueError(f"{name} needs a mapping of input roles to local files")
        if not isinstance(case.get("parameters", {}), dict):
            raise ValueError(f"{name} needs a parameter object")
        if case.get("control") == "error":
            expected = case.get("expected_error")
            if (not isinstance(expected, dict) or not isinstance(expected.get("stderr_contains"), str)
                    or not expected["stderr_contains"].strip() or "output" in case or "checks" in case):
                raise ValueError(f"{name} needs a specific expected_error.stderr_contains diagnostic")
            continue
        if (case.get("control") not in ("positive", "negative") or not isinstance(case.get("output"), str)
                or not case["output"] or "expected_error" in case
                or not isinstance(case.get("checks"), list) or not case["checks"]):
            raise ValueError(f"{name} needs a positive or negative control, a named output and numerical checks")
        for check in case["checks"]:
            if (not isinstance(check, dict) or not isinstance(check.get("pointer"), str)
                    or not check["pointer"].startswith("/") or not _number(check.get("expected"))
                    or not _number(check.get("abs_tol", 0)) or check.get("abs_tol", 0) < 0):
                raise ValueError(f"{name} needs a JSON pointer, finite expected value and nonnegative absolute tolerance")
    if not {"positive", "negative"} <= {case["control"] for case in cases}:
        raise ValueError("Supply both positive and negative numerical reference controls")
    return spec


def _stage(files, expected, root, catalog_path, home):
    # Each registration and Job sees the ordinary installed layout, scoped to this process's candidate station.
    shutil.copytree(config.HARNESS_ROOT / "gx_core", home / "gx_core", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copytree(config.CONFIG_DIR, home / "config", ignore=shutil.ignore_patterns(".plugin-install.lock"))
    for name in ("contracts", "adapters", "gx_libs"):
        if (config.HARNESS_ROOT / name).exists():
            (home / name).symlink_to(config.HARNESS_ROOT / name, target_is_directory=True)
    private = home / "config/workflow_packages.json"
    document = json.loads(private.read_bytes())
    private.write_text(json.dumps({**document, "plugins": []}))
    install_root = home / "plugins/installed"
    candidate = _install_files(files, expected, install_root, private)
    source = Catalog(root, catalog_path)
    pending = list(parse_manifest(files["gx_plugin.json"]).dependencies)
    seen = {(candidate["id"], candidate["version"])}
    while pending:
        dep = pending.pop()
        key = dep.id, dep.version
        if key in seen or (dep.optional and not source.has(key)):
            continue
        package = source.verified(key)
        _install_files(package.files, package.pin.digest, install_root, private)
        seen.add(key)
        pending.extend(package.manifest.dependencies)
    return candidate


def admit(source, expected, fixtures, root, catalog_path, *, install=True):
    files = read_package(source)
    controls = fixtures.read_bytes()
    spec = _fixtures(controls)
    with TemporaryDirectory(prefix="gx-plugin-admission-") as temp:
        work = Path(temp)
        home = work / "gx-h"
        candidate = _stage(files, expected, root, catalog_path, home)
        provider = candidate["id"] + "@" + candidate["version"]
        spec_path = work / "controls.json"
        spec_path.write_bytes(controls)
        process = subprocess.run([sys.executable, "-E", "-B", "-m", "gx_core.plugins.admission",
                                  provider, str(spec_path), str(fixtures.resolve().parent)],
                                 cwd=home, env={**os.environ, "GX_CODEX_OFFLINE": "1"}, capture_output=True, text=True)
        if process.returncode:
            raise ValueError(f"Could not verify staged {provider}: {process.stderr.strip() or process.stdout.strip()}")
        receipt = json.loads(process.stdout)
        result = {"candidate": candidate, "capability": spec["capability"],
                  "fixtures_sha256": hashlib.sha256(controls).hexdigest(), **receipt}
        if result["passed"] and install:
            result["installed"] = _install_files(files, expected, root, catalog_path)
        return result


def _case(conn, run, case, directory, capability, artifacts):
    from ..jobs.service import JobService
    from ..jobs.workflow import submit_workflow_job
    from ..p0.v62_evidence import _fact

    inputs = {}
    source_hashes = {}
    for role, filename in case["inputs"].items():
        source = (directory / filename).resolve(strict=True)
        content = source.read_bytes()
        digest = hashlib.sha256(content).hexdigest()
        artifact = artifacts.publish_bytes(namespace=run, rel_path=f"inputs/{digest}/{source.name}", run_id=run,
                                           kind="job_input", data=content)
        inputs[role] = artifact.artifact_ref
        source_hashes[role] = artifact.sha256
    job = submit_workflow_job(conn, run_id=run, operation_id=case["id"], family="plugin-fixture",
                              capability=capability, inputs=inputs, parameters=case.get("parameters", {}))
    service = JobService(conn)
    job = service.wait(job["job_id"])
    while not job["terminal"]:
        job = service.wait(job["job_id"])
    receipt = {"id": case["id"], "control": case["control"], "job_id": job["job_id"], "job_status": job["status"],
               "input_sha256": source_hashes, "parameters": case.get("parameters", {}), "exit_code": job["exit_code"]}
    if case["control"] == "error":
        expected = case["expected_error"]["stderr_contains"]
        stderr = next((item for item in job["outputs"] if item["kind"] == "job_stderr"), None)
        diagnostic = artifacts.read_bytes(stderr["artifact_ref"]).decode("utf-8", errors="replace") if stderr else ""
        last_line = next((line.strip() for line in reversed(diagnostic.splitlines()) if line.strip()), "")
        failure = job.get("failure") or {}
        passed = (job["status"] == "FAILED" and failure.get("observed") == "nonzero_exit" and
                  isinstance(job["exit_code"], int) and job["exit_code"] > 0 and expected in last_line)
        return {**receipt, "passed": passed, "expected_error": expected, "failure": failure,
                "stderr_sha256": stderr["sha256"] if stderr else None, "terminal_diagnostic": last_line}
    if job["status"] != "SUCCEEDED":
        return {**receipt, "passed": False, "failure": job["failure"]}
    output = next((item for item in job["outputs"] if item["output_name"] == case["output"]
                   and item["kind"] not in ("job_stdout", "job_stderr")), None)
    if output is None:
        return {**receipt, "passed": False, "failure": f"Missing named output {case['output']}"}
    receipt.update(output=case["output"], output_sha256=output["sha256"])
    try:
        document = artifacts.read_json(output["artifact_ref"])
    except (GxError, ValueError, UnicodeError) as exc:
        return {**receipt, "passed": False, "failure": str(exc)}
    checks = []
    for check in case["checks"]:
        try:
            value = _fact(document, check["pointer"])
        except (IndexError, KeyError, TypeError):
            value = None
        valid = _number(value)
        tolerance = Fraction(str(check.get("abs_tol", 0)))
        passed = valid and abs(Fraction(str(value)) - Fraction(str(check["expected"]))) <= tolerance
        checks.append({**check, "observed": value if valid else None, "passed": passed})
    return {**receipt, "checks": checks, "passed": all(check["passed"] for check in checks)}


def _measure(provider, spec, directory, state):
    from .. import budgets
    from ..artifacts import ArtifactService
    from ..capabilities import registry
    from ..jobs.service import JobService
    from ..p0 import catalog_index, schema
    from ..p0.operator import local_context
    from ..persistence import records, store
    from . import goal, loader

    capability = spec["capability"]
    identity = tuple(provider.split("@"))
    package = loader.bootstrap(selected=[identity]).get(*identity)
    if set(loader.capability_references(package, package.contributions)) != {capability}:
        raise ValueError(f"The fixture document must cover the package's sole measurement capability, {capability}")
    if not any(row.get("provider_sha256") == package.pin.digest and row["capability_version"] == capability
               for row in catalog_index.installed_methods()):
        raise ValueError(f"Staged {provider} did not expose {capability} in the method directory")
    with closing(store.open_store(state / "gx.db")) as conn:
        schema.install(conn)
        ctx = local_context(conn)
        catalog, binding = goal.for_start(ctx, [capability], [provider], required_providers={capability: package.pin.digest})
        method = registry.candidate(conn, capability)["manifest"]
        resources = method["resources"]
        if (method["kind"] not in ("SCIENTIFIC_TOOL", "UTILITY") or method["env_id"] != "control-plane-python"
                or resources.get("gpu") or resources.get("paid_api_calls")):
            raise ValueError("Fixture admission requires a local CPU analysis method in control-plane-python")
        budget = budgets.create_root(conn, run_id=None, actor=ctx.actor, profile_name="p0")
        with store.transaction(conn):
            run = records.create_run(conn, objective=f"Check public fixtures for {capability}",
                                     project_ref="plugin-fixture", actor=ctx.actor, budget_ref=budget, inputs={
                                         "plugin_binding": {**binding, "kind": "plugin_fixture"},
                                         "inputs": {"capability_catalog": catalog}})
            for status in ("AUDITING", "PLANNING", "ACTIVE"):
                store.transition(conn, machine="run", subject_id=run, to_state=status, actor=ctx.actor)
        artifacts = ArtifactService(conn)
        results = []
        try:
            conditions = {}
            for case in spec["cases"]:
                try:
                    row = _case(conn, run, case, directory, capability, artifacts)
                    if row.get("checks"):
                        selector = [row["input_sha256"], row["parameters"], row["output"],
                                    sorted(check["pointer"] for check in row["checks"])]
                        key = json.dumps(selector, sort_keys=True)
                        if conditions.setdefault(key, row["control"]) != row["control"]:
                            row.update(passed=False, failure="Identical inputs, parameters and readouts in opposing controls")
                    results.append(row)
                except (GxError, KeyError, ValueError, OSError) as exc:
                    results.append({"id": case["id"], "control": case["control"], "passed": False, "failure": str(exc)})
        finally:
            JobService(conn).cancel_for_run(run, reason="Plugin fixture measurement finished")
        return {"passed": all(row["passed"] for row in results), "run_id": run, "cases": results,
                "verified_provider": {"id": package.pin.id, "version": package.pin.version, "sha256": package.pin.digest}}


if __name__ == "__main__":
    provider, spec_path, directory = sys.argv[1:]
    path = Path(spec_path)
    result = _measure(provider, _fixtures(path.read_bytes()), Path(directory), path.parent / "state")
    print(json.dumps(result, allow_nan=False))
