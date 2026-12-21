"""Изолированное повторение B32 и I15 на раскрытом L15, без обучения."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

REVISION = "ddba6cecc71ec9598d17f6392fffe13a0e30227e"
B_ROOT = "653c39e4a2abe7f4f19cc3325d5a4c84db36e0bed65b2fef9ad34f5f2694ae8d"
I_ROOT = "0c3a15f00370af65faffd52c97806c2bf63bc15a176fc68ea77b1326d1f05627"
# Форматы конкретных текстов исходного эксперимента. Остальные файлы берём из Git как есть.
CRLF = (
    "docs/research/b812-lock.json", "tools/vnext/detection.py",
    "ml/experiments/behavior_b47.py", "ml/experiments/corpus_b812.py",
    "ml/experiments/v0_3_15_4/feature_v2.py", "ml/features/network_sensor_v0_5.py",
    "tools/vnext/context.py", "tools/vnext/features.py", "tools/vnext/graph.py",
)
FINAL_CRLF = (
    "docs/research/b2327/protocol.json", "docs/research/b1317/protocol.json",
    "docs/research/b1822/protocol.json", "lab/research/b1317/traffic.py",
)


def verify(path, expected):
    if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
        raise ValueError(f"SHA-256 mismatch: {path.name}")


def verify_i(folder):
    manifest = folder / "manifest.json"
    verify(manifest, I_ROOT)
    members = json.loads(manifest.read_bytes())
    if {p.name for p in folder.iterdir()} != set(members) | {"manifest.json"}:
        raise ValueError("I15 membership mismatch")
    for name, expected in members.items():
        verify(folder / name, expected)


def prepare(folder):
    subprocess.run(["git", "clone", "--quiet", "--shared", "--no-checkout", ".", folder], check=True)
    subprocess.run(["git", "-c", "core.autocrlf=false", "checkout", "--quiet", "--detach", REVISION],
                   cwd=folder, check=True)
    for name in CRLF + FINAL_CRLF:
        path = folder / name
        raw = path.read_bytes()
        if b"\r" in raw or not raw.endswith(b"\n"):
            raise ValueError(name)
        path.write_bytes(raw.replace(b"\n", b"\r\n") if name in CRLF else raw[:-1] + b"\r\n")
    pins = json.loads((folder / "docs/research/b2832/protocol.json").read_bytes())["config"]
    for name, expected in pins.items():
        verify(folder / name, expected)


def replay(target):
    from ml.experiments.b2832 import study as b

    b.verify(b.OUT / "locked", B_ROOT)
    with tempfile.TemporaryDirectory() as work:
        tmp = Path(work)
        if target == "I15":
            from ml.experiments.i15 import study as i
            verify_i(i.OUT / "locked")
            for name in ("opening.json", "protocol.sha"):
                shutil.copyfile(i.OUT / name, tmp / name)
            i.OUT = tmp
            i.run("repeat")
            verify_i(tmp / "repeat")
        else:
            from ml.experiments.b2832 import windows
            b.OUT = windows.OUT = tmp
            cache = tmp / "observations.jsonl"
            missing = b.generate(cache)
            b.package(cache, tmp / "repeat", b.sha(cache), missing)
            manifest = tmp / "repeat/integrity.json"
            expected = json.loads(Path("../Filin-Experiments/B2832/locked/integrity.json").read_bytes())
            actual = json.loads(manifest.read_bytes())
            changed = sorted(k for k in expected.keys() | actual.keys() if actual.get(k) != expected.get(k))
            if changed:
                raise ValueError(f"Different B32 members: {changed}")
            verify(manifest, B_ROOT)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", choices=["I15", "B32", "tests"])
    target = parser.parse_args().target
    with tempfile.TemporaryDirectory(dir="..", prefix="filin-replay-") as directory:
        folder = Path(directory).resolve()
        prepare(folder)
        env = dict(os.environ, OPENBLAS_NUM_THREADS="1", MKL_NUM_THREADS="1", OMP_NUM_THREADS="1")
        env.pop("PYTHONPATH", None)
        env.pop("PYTHONHOME", None)
        if target == "tests":
            args = ["-c", "import pytest,sys,pathlib; from ml.experiments.b2832 import windows; "
                    "windows.OUT = pathlib.Path.cwd(); sys.exit(pytest.main(sys.argv[1:]))", "-q", *sorted(str(p.relative_to(folder)) for p in
                    (folder / "ml/tests").glob("test_b1*.py")), "ml/tests/test_b2327_decision.py",
                    "ml/tests/test_b2832_transfer.py", "ml/tests/test_i15_joint.py"]
        else:
            args = ["-c", "import runpy,sys; runpy.run_path(sys.argv[1])['replay'](sys.argv[2])",
                    str(Path(__file__).resolve()), target]
        subprocess.run([sys.executable, "-B", *args], cwd=folder, env=env, check=True)
