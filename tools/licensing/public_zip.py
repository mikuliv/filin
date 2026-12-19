"""Сборка из Git и автономная проверка распакованного source-public."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path, PureWindowsPath
import re
import subprocess
import unicodedata
from zipfile import ZipFile, ZipInfo

PROFILE = "distribution/profiles/source-public.json"
MANIFEST = "licensing/repository-license-manifest.json"
GUIDE = "distribution/public/README.md"
SBOM = "sbom/public.spdx.json"
REQUIRED = {PROFILE, GUIDE, "LICENSE", "NOTICE", "AUTHORS.md", "COPYRIGHT.md",
            "CONTRIBUTING.md", "DCO.txt", "TRADEMARKS.md", "THIRD_PARTY_NOTICES.md",
            "LICENSES/MPL-2.0.txt", "LICENSES/CC-BY-4.0.txt", "REUSE.toml",
            "tools/licensing/public_zip.py", "requirements-ci.in"}


def sha(data):
    return hashlib.sha256(data).hexdigest()


def encode(value):
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode()


def check_paths(paths):
    seen = {}
    files = set()
    for path in sorted(paths):
        parts = path.split("/")
        prefix = ""
        for part in parts:
            if (not part or part.endswith((" ", ".")) or PureWindowsPath(part).is_reserved()
                    or re.search(r'[\\:*?"<>|\x00-\x1f]', part)):
                raise ValueError(path)
            prefix += "/" + part
            key = unicodedata.normalize("NFC", prefix).casefold()
            if seen.setdefault(key, prefix) != prefix or key in files:
                raise ValueError(path)
        files.add(key)


def selection(profile):
    paths = profile["includes"]
    check_paths(paths + ["README.md", SBOM, "delivery.json"])
    if (profile["id"] != "source-public" or profile["base"] != "source-core"
            or not REQUIRED.issubset(paths) or paths != sorted(paths)):
        raise ValueError("Invalid source-public profile")
    for path in paths:
        if re.search(r"(?i)(^|/)(\.git|\.filin-engineering|\.?venv|__pycache__|\.idea|\.vscode|datasets|artifacts)(/|$)|(^|/)\.env(?!\.example$)|handoff|browser_acceptance|\.(zip|gz|pcap\w*|db|sqlite3?|joblib|pkl|pem|key|log|bak|pyc)$", path):
            raise ValueError(path)
    return paths


def build(revision, out):
    def git(*args):
        return subprocess.check_output(["git", *args])

    commit = git("rev-parse", "--verify", "--end-of-options", revision+"^{commit}").decode().strip()
    tree = {}
    for entry in git("ls-tree", "-rz", commit).split(b"\0")[:-1]:
        info, name = entry.decode().split("\t", 1)
        mode, kind, oid = info.split()
        if mode in {"100644", "100755"} and kind == "blob":
            tree[name] = oid

    def read(path):
        return git("cat-file", "blob", tree[path])

    paths = selection(json.loads(read(PROFILE)))
    registry = json.loads(read(MANIFEST))
    rows = {r["path"]: r for r in registry["files"]}
    external = {r["path"] for r in json.loads(read("docs/research/historical-corpus-inventory.json"))["files"]}
    inventory = json.loads(read("sbom/repository.spdx.json"))
    inventory["name"] = "Filin source-public"
    inventory["documentNamespace"] = "https://github.com/mikuliv/filin/spdx/" + commit
    timestamp = int(git("show", "-s", "--format=%ct", commit))
    inventory["creationInfo"] = {
        "created": datetime.fromtimestamp(timestamp, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "creators": ["Tool: Filin-public_zip"],
    }
    inventory["comment"] = "Selected source files. See delivery.json for generated metadata."
    inventory["files"] = []
    data = {}
    for path in paths:
        row = rows[path]
        body = read(path)
        if (path in external or row["review_required"] or "source-core" not in row["distribution_profiles"]
                or sha(body) != row["sha256"] or b"\0" in body):
            raise ValueError(path)
        body.decode("utf-8")
        name = "README.md" if path == GUIDE else path
        data[name] = body
        inventory["files"].append({
            "fileName": "./"+name, "SPDXID": "SPDXRef-File-"+sha(name.encode()),
            "checksums": [{"algorithm": "SHA256", "checksumValue": sha(body)}],
            "licenseConcluded": row["license_expression"], "licenseInfoInFiles": ["NOASSERTION"],
            "copyrightText": row["copyright_holder"] or "NOASSERTION"})
    data[SBOM] = encode(inventory)
    data["delivery.json"] = encode({"revision": commit, "profile": "source-public",
                                    "source_paths": {"README.md": GUIDE},
                                    "sha256": {p: sha(b) for p, b in data.items()}})
    out.mkdir(parents=True, exist_ok=True)
    target = out / f"Filin-source-public-{commit[:12]}.zip"
    with ZipFile(target, "x") as archive:
        for path, body in sorted(data.items()):
            info = ZipInfo(path, (1980, 1, 1, 0, 0, 0))
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            archive.writestr(info, body)
    checksum = sha(target.read_bytes())
    with Path(str(target)+".sha256").open("x", encoding="ascii", newline="\n") as stream:
        stream.write(f"{checksum}  {target.name}\n")
    print(target, len(data), checksum)


def verify(root):
    paths = []
    for item in root.rglob("*"):
        if item.is_symlink() or getattr(item, "is_junction", lambda: False)():
            raise ValueError(item)
        if not item.is_dir():
            paths.append(item.relative_to(root).as_posix())
    check_paths(paths)
    manifest = json.loads((root / "delivery.json").read_bytes())
    expected = manifest["sha256"]
    source = set(selection(json.loads((root / PROFILE).read_bytes())))
    if (manifest["profile"] != "source-public" or not re.fullmatch("[0-9a-f]{40}", manifest["revision"])
            or manifest["source_paths"] != {"README.md": GUIDE}
            or set(expected) != (source - {GUIDE}) | {"README.md", SBOM}
            or set(paths) != set(expected) | {"delivery.json"}):
        raise ValueError("Unexpected inventory")
    for name in paths:
        if name != "delivery.json" and sha((root/name).read_bytes()) != expected[name]:
            raise ValueError(name)
    print(manifest["revision"], len(paths), "OK")


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    commands = cli.add_subparsers(required=True, dest="command")
    builder = commands.add_parser("build")
    builder.add_argument("revision")
    builder.add_argument("out", type=Path)
    commands.add_parser("verify").add_argument("root", type=Path)
    args = cli.parse_args()
    if args.command == "build":
        build(args.revision, args.out)
    else:
        verify(args.root)
