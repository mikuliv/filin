"""Диагностика C5-R по фактическим строкам каждого окна, по правилам B47."""

import io, hashlib, joblib, sys, time, json
from tempfile import TemporaryDirectory
from pathlib import Path
from ml.experiments import evaluate_b47 as old
from .audit import ROOT, OLD, DOC, read, save, sha
from .observations import CACHE, DATA, verify, lab, b


def legacy():
    raw = (OLD / "reconstructed.joblib").read_bytes()
    if hashlib.sha256(raw).hexdigest() != read(DOC / "b812-lock.json")["history"]:
        raise ValueError("history")
    model = joblib.load(io.BytesIO(raw))
    if old.fingerprints(model) != read(DOC / "detection-b47-lock.json")["models"]:
        raise ValueError("parameters")
    return model


def features(i):
    folder = DATA / f"run{i:03}"
    verify(folder)
    source = CACHE / (folder.name + ".json")
    data = read(source)
    streams = [
        (folder / "raw" / name).read_bytes().splitlines()
        for name in ("conn.log", "http.log")
    ]
    with TemporaryDirectory(dir=ROOT) as temp:
        path = Path(temp)
        for x in data:
            for j, name in enumerate(("conn.log", "http.log")):
                lines = [streams[j][ref[j + 1]] for ref in x["links"]]
                if any(
                    lab.canonical_digest(json.loads(s)) != link[j + 4]
                    for s, link in zip(lines, x["links"])
                ):
                    raise ValueError("offset")
                (path / name).write_bytes(b"\n".join(lines) + b"\n")
            obs = x["obs"]
            events = x["events"]
            env, _ = lab.SessionFeatureAdapter().extract_window(
                path, obs["bundle_id"], 0, window_duration_seconds=1.0  # frozen B projection
            )
            bundle = lab.build_feature_bundle(
                obs,
                events,
                legacy_values=list(env["features"].values()),
                interaction_graph=lab.build_interaction_graph([obs], [events]),
            )
            values = b.project(bundle)
            if (
                len(values) != 139
                or sum(
                    k.startswith("legacy_network_v2.") and v is not None
                    for k, v in values.items()
                )
                != 51
            ):
                raise ValueError("legacy")
            yield dict(id=obs["bundle_id"], x=values)


def load(i):
    dest = ROOT / "legacy"
    dest.mkdir(exist_ok=True)
    p = dest / f"run{i:03}.json"
    if not p.exists():
        tmp = p.with_suffix(".tmp")
        save(tmp, list(features(i)))
        tmp.replace(p)
    return read(p)


if __name__ == "__main__":
    for i in range(2, 152):
        for _ in range(90):
            if (CACHE / f"run{i:03}.json").exists():
                break
            time.sleep(1)
        else:
            break
        load(i)
        print(i, flush=True)
