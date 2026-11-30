#!/usr/bin/env python3
"""Restore CataPro, its 30 released regression heads and both author-specified encoders."""
import argparse
import hashlib
import os
from pathlib import Path
import subprocess
import tempfile

PRODUCT = Path(__file__).resolve().parents[3]
DEFAULT_DESTINATION = PRODUCT / "gx-h/var/science-assets/enzyme-activity/catapro"
DEFAULT_STATION = Path(os.environ.get("GX_ASH_PROJ_ROOT", PRODUCT.parents[2]))
GITHUB = "https://raw.githubusercontent.com/zchwang/CataPro/cc89b2c81768665cf6fd76dfda607ce88691f601"
PROTT5 = "https://huggingface.co/Rostlab/prot_t5_xl_uniref50/resolve/973be27c52ee6474de9c945952a8008aeb2a1a73"
MOLT5 = "https://huggingface.co/laituan245/molt5-base-smiles2caption/resolve/7b7d4b0ab8b66b351e669b1f66272418ba15c3d9"
PROXY = "http://127.0.0.1:7890"

# Paths use the original author inference layout under upstream/.
FILES = {
    "LICENSE": "da9a3db7a92c9b107463fca79932896cc0e7e903ca0f50faa9930be0a702736a",
    "README.md": "630334338c39569cf8ce82a24a89c0002213dce9d4435cf96660287d950a18b5",
    "inference/act_model.py": "ee2c703464d0852630fcb7c4bb582b8dbb3013270e89cba4f1de77850d3f4091",
    "inference/catapro_test-pred.csv": "6f727e2f06e06a39cd4a058be386fbd01792e12cd7aba7c3e1df4cd914ce4a79",
    "inference/generate_features.py": "36831b9f5ec3e5e7a1cab2871d7dec00921107094d2e97dd5b54b39a490e6bf7",
    "inference/model.py": "9ce8f350e435d1648d4ac22ffaf9bb326a7f65720bd669c9ea391600b47c85dd",
    "inference/predict.py": "5ac312b4b6338b9225a5aa122c2283c34ece50a0108d35cf46678b0619c4d825",
    "inference/utils.py": "16fcc2931e25319f647e09f91173b873c0f1c279fc1b7f7e5f4da039d8c1f1a6",
    "models/Km_models/0_bestmodel.pth": "66048383c1e66ffbaf73e99c94dfc7bfcdaf489e97927250e66d04726864bd0f",
    "models/Km_models/1_bestmodel.pth": "66ee695d1c8a99007c2e6b1c145969b7f05161bba355a2e2849ef3dbf7206770",
    "models/Km_models/2_bestmodel.pth": "838f90947f9c1f2f0fc8212ad1fce1b03d9b33ad89ef9dbc0ee512ce34f8e037",
    "models/Km_models/3_bestmodel.pth": "1863260e4aef650060bf0ad36bf34a1eec9f499e4405dbf39e0c116c5dd6d0cc",
    "models/Km_models/4_bestmodel.pth": "b90a8a427aa861374a4f80a99f4f04f526593af5d6681c7146777b8a93a28ac7",
    "models/Km_models/5_bestmodel.pth": "8807237a18642ac858d49f994537c2da31bb96a7007e0768d829721b2c154151",
    "models/Km_models/6_bestmodel.pth": "1e0303c3a005dea180b72fbcf6cab784ddf581927e981da57266e065e5a5b7f2",
    "models/Km_models/7_bestmodel.pth": "21a69e9b9961577320143382eadc07b2939010c806a351463e3c2059e18dfc69",
    "models/Km_models/8_bestmodel.pth": "8566ef1a56c9d508b95e2f8c5b0df1c562d8a67c92da0d59a388759c2f30624f",
    "models/Km_models/9_bestmodel.pth": "3fc9c3196421f0f084d15559d3619fbc08acc43db50d265d27aac8d191959857",
    "models/act_models/0_bestmodel.pth": "6a38ace2a44d6cbd989a76973300ca077eb7323b6ad2d7fd2e5895f7d77b13fe",
    "models/act_models/1_bestmodel.pth": "ee485c965b49433b5b192702b32c89baa6316c3f3c732591ca8e748cd5557306",
    "models/act_models/2_bestmodel.pth": "c493ca3400a01670f981201672eee76034b98d4c7aa7a19d9e85777c8a32f348",
    "models/act_models/3_bestmodel.pth": "c0e0577e11b56bf1df2715cfea2a3727eeb814da0f59c96c6395920b692d03d3",
    "models/act_models/4_bestmodel.pth": "6947ba539fca180f55dae092844a234a65a6480090e5c6d98c2d0f544e99d955",
    "models/act_models/5_bestmodel.pth": "e080273e2dbdd26e5896ee1b378846f03089c329cefb0a1b1ab69dcf6a2795c2",
    "models/act_models/6_bestmodel.pth": "b019f3dab8968a2d6bd7e75417ec31c3c6cf8bd82d8ab2430fce0df554278b2e",
    "models/act_models/7_bestmodel.pth": "501db2e6bee884a5b2628f5c3ad8901f1ac3a8fa5da3d373fa138bd217c5511b",
    "models/act_models/8_bestmodel.pth": "794782ece8d74cac9ae5c4d421abbbf65b8e3f4d2bdb3a803193f18376f78726",
    "models/act_models/9_bestmodel.pth": "dc1dba2561fd7d279af57b0647071dcf0b7f8b9a4de65d794dce42fc4f4c6a2c",
    "models/kcat_models/0_bestmodel.pth": "1d03172a3e13e28a1dabbd28af563580a370e5cb6b2997001e2d2fdd05d50362",
    "models/kcat_models/1_bestmodel.pth": "60d077f26004786b37fbf6d21f5b72f1f099d9cb18cf3ebdf1382a08a8827507",
    "models/kcat_models/2_bestmodel.pth": "a2dad94c2630d248767ab1bb7d39aeb06016cb31e8f7a3bc0a43f5c4718483dd",
    "models/kcat_models/3_bestmodel.pth": "8dae016307316258683c6482474dc4875b6be85af30d08da4ff97e68dc8dee8c",
    "models/kcat_models/4_bestmodel.pth": "e93eca6cd0bceafba128a2f514da6814c92553c3856c1762b5add7422bbfb1c3",
    "models/kcat_models/5_bestmodel.pth": "fa89326f7601ff5bee54ad92d6767e8eb517404fb548072400bf272fafc894aa",
    "models/kcat_models/6_bestmodel.pth": "458b6e5b3180e5c102b13272edad74757efa33656be8ba018d975fe7575cb065",
    "models/kcat_models/7_bestmodel.pth": "2f715f725bc357253d0c4da798f27faac9b405f21a18a8edb1e1d6e4a1b7da56",
    "models/kcat_models/8_bestmodel.pth": "8584b8edf7c82809270da8a021a546389cafed1da1da389149923418718f95af",
    "models/kcat_models/9_bestmodel.pth": "e27c82a3cf4fd72f1cda753d9c479ae013e2b97df7c805a295c7f279e4e5bc5c",
    "models/molt5-base-smiles2caption/config.json": "459c85bbfe0ea6b713995f642af78a0db2fece550313c5774484ec54c089f54a",
    "models/molt5-base-smiles2caption/pytorch_model.bin": "111fc277b175d7b0586905424448e20f1dce1dc1b1e912c6e447921b7d8621b1",
    "models/molt5-base-smiles2caption/special_tokens_map.json": "4720c0fddbe4c5991334f85ad7073d9bd0a294a8ba4641a2f8dab614ca825949",
    "models/molt5-base-smiles2caption/spiece.model": "d60acb128cf7b7f2536e8f38a5b18a05535c9e14c7a355904270e15b0945ea86",
    "models/molt5-base-smiles2caption/tokenizer.json": "fe2ebbbbde2985be723e0ce18217853e4020c5e9d35bd07be2c27ab9d3ead57a",
    "models/molt5-base-smiles2caption/tokenizer_config.json": "aa7b635caaf0cda79f9fa1bc1bf1d19413c4e31991a04a7f4774f786b26b0443",
    "models/prot_t5_xl_uniref50/config.json": "899fe63bf0178fd23583eca238ade81d56a1779c344741f391c3902855c64b77",
    "models/prot_t5_xl_uniref50/pytorch_model.bin": "c06141d42e93c12b5f6d95c701952156bd4079661f5f2d981d0d2036ba96dae9",
    "models/prot_t5_xl_uniref50/special_tokens_map.json": "4720c0fddbe4c5991334f85ad7073d9bd0a294a8ba4641a2f8dab614ca825949",
    "models/prot_t5_xl_uniref50/spiece.model": "74da7b4afcde53faa570114b530c726135bdfcdb813dec3abfb27f9d44db7324",
    "models/prot_t5_xl_uniref50/tokenizer_config.json": "a5064475340d80a560463f49921407d901eef3e89667a931eb81a186633eff4b",
    "samples/sample_inp.csv": "e1a0bea100b158f3a6a7fe1a25b49995ee9cf4aefeffb8c841d1d25e0c285ddd",
}


def upstream_url(relative_path):
    for folder, base in (("models/prot_t5_xl_uniref50/", PROTT5),
                         ("models/molt5-base-smiles2caption/", MOLT5)):
        if relative_path.startswith(folder):
            return f"{base}/{relative_path[len(folder):]}"
    return f"{GITHUB}/{relative_path}"


def matches(path, expected):
    if not path.is_file():
        return False
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest() == expected


def restore(destination, local_source):
    root = destination / "upstream"
    env = os.environ.copy()
    bypass = env.get("no_proxy", env.get("NO_PROXY", "")).split(",")
    local_only = ",".join(name for name in bypass if name in {"127.0.0.1", "localhost", "::1"})
    env.update(no_proxy=local_only, NO_PROXY=local_only)
    for name, expected in FILES.items():
        path = root / name
        if matches(path, expected):
            print(f"Verified {name}", flush=True)
            continue
        local = local_source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=path.parent) as directory:
            stage = Path(directory) / path.name
            if matches(local, expected):
                stage.symlink_to(local.resolve())
                origin = "Linked local original"
            else:
                subprocess.run([
                    "curl", "--disable", "--proxy", PROXY, "--proto", "=https", "--proto-redir", "=https",
                    "--user-agent", "GX-Science/1 (research asset retrieval)",
                    "--fail", "--location", "--silent", "--show-error", "--connect-timeout", "10",
                    "--max-time", "3600", "--output", str(stage), upstream_url(name),
                ], check=True, env=env)
                if not matches(stage, expected):
                    raise ValueError(f"Author asset SHA-256 mismatch: {name}")
                origin = "Downloaded"
            stage.replace(path)
            print(f"{origin} {name}", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--destination", type=Path, default=DEFAULT_DESTINATION)
    parser.add_argument("--local-source", type=Path,
                        default=DEFAULT_STATION / "GX-harness/external/paper-backends/catapro",
                        help="Read-only original CataPro directory for reuse before downloading.")
    args = parser.parse_args()
    restore(args.destination, args.local_source)


if __name__ == "__main__":
    main()
