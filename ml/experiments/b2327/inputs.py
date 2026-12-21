"""Подготовить отсутствующие в B22 трассы B12 один раз."""

from pathlib import Path
import json, shutil, time
from ml.experiments.b1822.archive import (
    OLD,
    OUT,
    ROOT,
    DOC,
    trace,
    rows,
    check,
    sha,
    read,
    save,
    verified,
)
from ml.experiments.campaign_b812 import read_window
from ml.experiments.b1317.observations import CACHE, DATA

DIR = ROOT.parent / "B2327"
REPORT = DOC.parent / "b2327"
SIM = DIR / "b12.jsonl"


def prepare():
    DIR.mkdir(exist_ok=True)
    if shutil.disk_usage(DIR).free < 55 * 2**30:
        raise ValueError("reserve")
    tag = DIR / "manifest.json"
    deps = {
        p.name: sha(p)
        for p in (
            Path(__file__),
            DOC / "results.json",
            OUT.parent / "b812-lock.json",
            Path("tools/vnext/detection.py"),
            Path("ml/experiments/b1822/archive.py"),
        )
    }
    if tag.exists():
        meta = read(tag)
        if deps != meta["deps"]:
            raise ValueError("dependencies")
        check(SIM, meta["digest"])
        return
    start = time.monotonic()
    tmp = SIM.with_suffix(".partial")
    with tmp.open("w", encoding="utf8", newline="\n") as f:
        for i, x in enumerate(v for v in rows() if v["phase"] == "holdout"):
            e, o = read_window(OLD / x["id"] / "data", i % 20, x)
            if o["canonical_digest"] != x["digest"]:
                raise ValueError("observation")
            t = trace(
                dict(obs=o, events=e, state="unknown", native=x["native"], q=x["q"])
            )
            f.write(
                json.dumps(
                    dict(id=x["digest"], trace=t, events=e),
                    separators=(",", ":"),
                    allow_nan=False,
                )
                + "\n"
            )
    if i != 959:
        raise ValueError("count")
    tmp.replace(SIM)
    save(tag, dict(digest=sha(SIM), deps=deps, seconds=time.monotonic() - start))


def inputs(name):
    previous = read(DOC / "results.json")
    path = verified(name)
    check(path, previous["archive"][name])
    if name == "sim":
        prepare()
        with path.open(encoding="utf8") as f, SIM.open(encoding="utf8") as cache:
            for a, b in zip(f, cache, strict=True):
                row, extra = json.loads(a), json.loads(b)
                if row["id"] != extra["id"]:
                    raise ValueError("alignment")
                yield row | extra
    else:
        result = read(OUT / "results.json")
        group = None
        with path.open(encoding="utf8") as f:
            for line in f:
                row = json.loads(line)
                if group != row["group"]:
                    group = row["group"]
                    file = CACHE / (group + ".json")
                    check(file, result["cache"][file.name])
                    records = read(file)
                    folder = DATA / group
                    check(folder / "receipt.json", result["receipts"][group])
                    check(
                        folder / "raw/sensor.txt",
                        read(folder / "receipt.json")["files"]["sensor.txt"],
                    )
                    drops = int(
                        next(
                            x.split()[0]
                            for x in (folder / "raw/sensor.txt")
                            .read_text()
                            .splitlines()
                            if "packets dropped by kernel" in x
                        )
                    )
                item = records[row["slot"]]
                if item["obs"]["bundle_id"] != row["id"]:
                    raise ValueError("alignment")
                yield row | dict(events=item["events"], drops=drops)


if __name__ == "__main__":
    prepare()
