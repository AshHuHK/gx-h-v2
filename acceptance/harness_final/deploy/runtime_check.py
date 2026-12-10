"""Check installed contracts, role projections, catalog registrations and optional archives."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import sys

PRODUCT_PATHS=("gx-h/gx_core","gx-h/config","gx-h/contracts","gx-h/plugins","gx-h/adapters","bin")
ARCHIVE_MAP={
    "reactions":"indexes/reaction-names/rhea139-142.sqlite",
    "rhea":"indexes/rhea142-sprot2026_03/lookup.sqlite",
    "enzyme":"indexes/enzyme-food-20260128-sprot2026_03/lookup.sqlite",
    "kinetics":"kinetics/brenda2026.1-sabio20260920-v1.sqlite",
}
BOLTZ_INIT_PATCH="patches/boltz-v2.2.1-fast-trunc-normal-init.patch"


def check_boltz_init_patch(root):
    """Verify any installed Boltz-2 repo carries the fast torch.nn.init.trunc_normal_ patch."""
    patch_file=root/BOLTZ_INIT_PATCH
    if not patch_file.is_file():
        raise ValueError(f"Missing required Boltz initialization patch file: {patch_file}")
    candidates=[]
    sibling=root.parent/"repos/boltz/src/boltz/model/layers/initialize.py"
    if sibling.is_file():
        candidates.append(sibling)
    conda_root=root.parent/"science-root/conda/envs/boltz2_latest/lib"
    if conda_root.is_dir():
        for sp in sorted(conda_root.glob("python*/site-packages")):
            direct=sp/"boltz/model/layers/initialize.py"
            if direct.is_file():
                candidates.append(direct)
            for pth in sorted(sp.glob("*boltz*.pth")):
                for line in pth.read_text(encoding="utf-8",errors="replace").splitlines():
                    line=line.strip()
                    if not line or line.startswith("#") or line.startswith("import "):
                        continue
                    target=Path(line)/"boltz/model/layers/initialize.py"
                    if target.is_file():
                        candidates.append(target)
    seen=[]
    for cand in candidates:
        resolved=cand.resolve()
        if resolved not in seen:
            seen.append(resolved)
    if not seen:
        return {"patch":BOLTZ_INIT_PATCH,"patch_sha256":digest(patch_file),"targets":[],"status":"missing"}
    targets=[]
    for target in seen:
        text=target.read_text(encoding="utf-8",errors="replace")
        has_fast="torch.nn.init.trunc_normal_" in text and "generator=_private_generator(" in text
        has_slow="truncnorm.rvs(" in text
        if has_slow or not has_fast:
            raise ValueError(
                f"Boltz initialize.py at {target} does not match the fast private-generator trunc_normal_init_ "
                f"patch (unpatched scipy truncnorm.rvs can stall Boltz-2 loading for ~40 min). Apply {patch_file}: "
                f"git -C {target.parents[4]} apply {patch_file}"
            )
        targets.append({"path":str(target),"sha256":digest(target),"status":"applied"})
    return {"patch":BOLTZ_INIT_PATCH,"patch_sha256":digest(patch_file),"targets":targets,"status":"applied"}


def digest(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source,"sha256").hexdigest()


def git(site,*args):
    return subprocess.check_output(["git","-C",str(site),*args],text=True).strip()


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("site",type=Path)
    args=parser.parse_args()
    root=args.site.resolve()
    # The product contract and role code are imported from the deployment under check.
    sys.path.insert(0,str(root/"gx-h"))
    from gx_core import contracts
    from gx_core.hostobs import host_policy
    from gx_core.plugins.catalog import package_digest
    hashes=contracts.contract_digest()
    assert hashes==json.loads((root/"gx-h/contracts/CONTRACT_SHA").read_bytes())
    roles={}
    for model in sorted(host_policy.PROJECT_MODELS):
        for floor in (None,*sorted(host_policy.PROJECT_WORKER_EFFORT_FLOORS)):
            doc,_=host_policy._native_policy_for_model(model,floor)
            pins=host_policy.native_role_pins(doc)
            roles[model+"@"+(floor or "default")]=dict(sorted(pins.items()))
    registry=root/"gx-h/config/workflow_packages.json"
    catalog=json.loads(registry.read_bytes())
    registered = {row["path"]: row["sha256"] for row in catalog["plugins"]}
    packages = [*catalog["plugins"], *catalog.get("archived_plugins", [])]
    installed = {row["path"]: row["sha256"] for row in packages}
    if len(installed) != len(packages):
        raise ValueError("Duplicate installed package registrations.")
    for name, expected_pin in installed.items():
        actual_pin = package_digest(root / "gx-h/plugins/installed" / name)
        if actual_pin != expected_pin:
            raise ValueError(f"Installed bytes for {name} give {actual_pin}, expected {expected_pin}.")
    data=root/"gx-h/var/science-assets/yeast-archive"
    expected=json.loads((root/"gx-h/plugins/installed/org.gx.yeast-enzyme-archive/1.0.0/snapshots.json").read_bytes())
    archives={}
    for name,item in ARCHIVE_MAP.items():
        path=data/item
        observed=digest(path) if path.is_file() else None
        archives[name]={"path":item,"expected":expected[name],"observed":observed,
                        "status":"ready" if observed==expected[name] else "missing" if observed is None else "wrong_snapshot"}
    boltz_patch=check_boltz_init_patch(root)
    out={"head":git(root,"rev-parse","HEAD"),"python":sys.version.split()[0],
        "trees":{path:git(root,"rev-parse","HEAD:"+path) for path in PRODUCT_PATHS},
        "config_files":{rel:digest(root/rel) for rel in (
              "gx-h/config/workflow_packages.json","gx-h/config/science_site_access.json",
              "gx-h/config/codex_project_role_pins.json","gx-h/contracts/CONTRACT_SHA")},
        "contract":hashes["__combined__"],"schema":hashes["db_schema.sql"],
        "native_role_pins_verified":roles,"registered_plugins":registered,"installed_package_digests_verified":len(installed),
        "archives":archives,"upstream_patches":{"boltz_trunc_normal_init":boltz_patch}}
    print(json.dumps(out,indent=2))


if __name__=="__main__":
    main()
