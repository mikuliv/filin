"""Запуск из корня Filin-B. Каждый проход заново читает открытый корпус."""

import json, sys, platform, time, subprocess, shutil
from collections import Counter
from pathlib import Path
from importlib.metadata import version
import numpy as np
import psutil
from threadpoolctl import threadpool_limits
from .leaf import digest, RUNS, OUT, PLAN, load, require, datetime
from .windows import observations, windows
from .evaluate import evaluate, losses, sha


def encode(x):
    return (
        json.dumps(
            x,
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
        + b"\n"
    )


def generate(cache):
    unavailable = {}
    with cache.open("x", encoding="utf8") as out:
        for run in RUNS:
            try:
                stats, logs = load(run)
            except FileNotFoundError:
                unavailable[run] = "missing_source"
                continue
            for x in observations(run, stats, logs, []):
                out.write(json.dumps(x, separators=(",", ":")) + "\n")
            print(run, flush=True)
    return unavailable


def spread(xs):
    vals = [x for x in xs if x is not None]
    return (
        dict(
            n=len(vals),
            median=float(np.median(vals)),
            mean=float(np.mean(vals)),
            min=min(vals),
            max=max(vals),
        )
        if vals
        else dict(n=0)
    )


def metrics(values, seconds):
    n = len(values)
    require(n and seconds > 0, "denominator")
    states = Counter(x["state"] for x in values)
    accepted = states["positive"] + states["negative"]
    return dict(
        n=n,
        accepted=accepted,
        states=states,
        coverage=accepted / n,
        abstention=states["abstain"] / n,
        positiveRate=states["positive"] / n,
        perHour=states["positive"] * 3600 / seconds if accepted else None,
        scores=spread(x["score"] for x in values),
        reasons=Counter(k for x in values for k in x["reasons"]),
    )


def client(logs, i):
    h = sorted(logs["http" + i], key=lambda x: x["ts"])
    flows = logs["conn" + i]
    counts = Counter(x["uid"] for x in h)
    assets = [x for x in h if x["uri"] in ("/style.css", "/mark.svg")]
    return dict(
        http=len(h),
        tcp=len(flows),
        requestsPerConnection=sorted(counts.values()),
        reused=sum(n > 1 for n in counts.values()),
        seconds=spread(x["duration"] for x in flows),
        gapsSeconds=spread(y["ts"] - x["ts"] for x, y in zip(h, h[1:])),
        errors=sum(x["status_code"] >= 400 for x in h) / len(h),
        sent=sum(x["orig_bytes"] for x in flows),
        received=sum(x["resp_bytes"] for x in flows),
        assets=len(assets),
        assetShare=len(assets) / len(h),
        notModified=sum(x["status_code"] == 304 for x in h),
        chrome=sum("Chrome" in x.get("user_agent", "") for x in h),
        dns="loop" + i in logs,
    )


def describe(rows, seconds):
    return dict(
        n=len(rows),
        methods={
            k: metrics([x["methods"][k] for x in rows], seconds)
            for k in rows[0]["methods"]
        },
        outside=sum(x["diagnostics"]["applicability"] == "outside" for x in rows),
        conflicts=sum(x["diagnostics"]["mlConflict"] for x in rows),
        described=sum(bool(x["diagnostics"]["description"]) for x in rows),
        review=sum(x["diagnostics"]["review"] for x in rows),
    )


def comparisons(infos, answers, clients, inventory):
    seconds = sum(a["seconds"] for a in inventory.values())
    bykind = {}
    for kind in PLAN["windows"]:
        ix = [j for j, x in enumerate(infos) if x["kind"] == kind]
        if not ix:
            continue
        rows = [answers[j] for j in ix]
        groups = {
            r: [answers[j] for j in ix if infos[j]["run"] == r] for r in inventory
        }
        summary = describe(rows, seconds)
        summary["runs"] = {
            r: describe(g, inventory[r]["seconds"]) for r, g in groups.items() if g
        }
        summary["omitOne"] = {
            k: spread(
                (
                    sum(x["methods"][k]["state"] == "positive" for x in rows)
                    - sum(x["methods"][k]["state"] == "positive" for x in g)
                )
                / (len(rows) - len(g))
                for g in groups.values()
                if len(rows) > len(g)
            )
            for k in ("D2", "D3", "R0", "R2", "R3")
        }
        summary["features"] = {
            k: spread(infos[j]["v"][k] for j in ix) for k in PLAN["features"]
        }
        summary["crosses"] = sum(infos[j]["crosses"] for j in ix)
        bykind[kind] = summary
    triples = {}
    for ix, x in enumerate(infos):
        ident = x["id"]
        sensor = "/".join(ident.split("/")[:2])
        if x["kind"] == "session_http":
            c = clients[sensor]
            c.setdefault("sessions", []).append(
                dict(
                    id=ident,
                    features=x["v"],
                    methods={
                        k: answers[ix]["methods"][k] for k in ("D2", "D3", "R2", "R3")
                    },
                    description=answers[ix]["diagnostics"]["description"],
                )
            )
        if x["kind"] == "triple":
            pair = triples.setdefault(ident.split(".")[0], [[], []])
            pair[int(x["target"])].append(answers[ix]["methods"]["D2"]["score"])
    delta = {
        k: dict(target=b, other=spread(a), difference=float(np.mean(b) - np.mean(a)))
        for k, (a, b) in triples.items()
        if a and b
    }
    lookup = {a["id"]: a["methods"] for a in answers}
    paired = [
        (a, lookup[k.replace("/session/", "/session_http/")])
        for k, a in lookup.items()
        if "/session/" in k
    ]
    return dict(
        matchedChannels={
            m: dict(
                n=len(paired),
                changed=sum(u[m]["state"] != v[m]["state"] for u, v in paired),
                httpMinusFull=spread(v[m]["score"] - u[m]["score"] for u, v in paired),
            )
            for m in ("D2", "D3", "R2", "R3")
        },
        seconds=seconds,
        series=bykind,
        clients=clients,
        matched404=delta,
        delta404=spread(x["difference"] for x in delta.values()),
    )


def git(*args):
    return subprocess.check_output(["git", *args], text=True).strip()


def verify(folder, expected):
    p = folder / "integrity.json"
    require(p.resolve() == folder.resolve() / p.name, "path")
    require(sha(p) == expected, "root")
    contents = json.loads(p.read_bytes())
    require(
        set(contents) | {"integrity.json"} == {x.name for x in folder.iterdir()},
        "members",
    )
    for name, h in contents.items():
        require((folder / name).resolve() == folder.resolve() / name, "path")
        require(sha(folder / name) == h, "member")
    return True


def package(cache, folder, cache_sha, unavailable=None):
    require(sha(cache) == cache_sha, "cache digest")
    unavailable = unavailable or {}
    require(folder.parent == OUT and not folder.exists(), "destination")
    folder.mkdir()
    inventory, clients, excluded = {}, {}, {}
    expected = []

    for run in RUNS:
        if run in unavailable:
            continue
        stats, logs = load(run)
        inventory[run] = stats
        excluded[run] = []
        for i in "01":
            clients[run + "/" + i] = client(logs, i)
            for kind, slot, fs, h in windows(
                logs,
                i,
                datetime.fromisoformat(stats["source"]["start"]).timestamp(),
                excluded[run],
            ):
                expected.append(
                    (
                        f"{run}/{i}/{kind}/{slot}",
                        sorted((x["log"], x["offset"]) for x in fs + h),
                    )
                )
    with cache.open(encoding="utf8") as stream:
        data = [json.loads(line) for line in stream]
    infos = [x["info"] for x in data]
    require(
        expected == [(x["id"], sorted(map(tuple, x["offsets"]))) for x in infos]
        and len(set(x["id"] for x in infos)) == len(infos),
        "coverage",
    )
    answers, domain = evaluate(data, inventory)
    report = comparisons(infos, answers, clients, inventory)
    report.update(domain=domain, losses=losses(data, inventory))
    report["contextModes"] = {
        r: dict(
            A=sum(v["records"]["http" + i] for i in "01"),
            B=v["matched"],
            C=v["contextHits"],
            D=v["jointHits"],
        )
        for r, v in inventory.items()
    }
    full = [x["x"] for x in data if x["x"] is not None]
    report["legacyRanges"] = {k: spread(x[k] for x in full) for k in PLAN["legacy"]}
    for x in data:
        if x["x"] is not None:
            x["info"]["legacyDigest"] = digest(encode(x["x"]))
            x["info"]["legacyMissing"] = [
                k for k in PLAN["legacy"] if x["x"][k] is None
            ]
    versions = {
        k: version(k)
        for k in (
            "numpy",
            "scipy",
            "scikit-learn",
            "dpkt",
            "psutil",
            "joblib",
            "threadpoolctl",
        )
    }
    code = git("log", "-1", "--format=%H", "--", "ml/experiments/b2832")
    require(
        code
        and not git(
            "status",
            "--porcelain",
            "--",
            "ml/experiments/b2832",
            "docs/research/b2832/protocol.json",
        ),
        "uncommitted",
    )
    require(
        len(answers) == len(infos)
        and all(
            a["id"] == x["id"]
            and set(a["methods"]) == set("R0 R2 R3 D0 D1 D2 D3 D4 D5 C5-R".split())
            for a, x in zip(answers, infos, strict=True)
        ),
        "method coverage",
    )
    files = dict(
        protocol=PLAN,
        input_manifest=inventory,
        observations_manifest=infos,
        exclusions=dict(
            missing=unavailable,
            session=excluded,
            historical="no execution boundaries or one-to-one pairing",
        ),
        environment=dict(
            python=sys.version, os=platform.platform(), libraries=versions, code=code
        ),
        results=report,
        model_manifest=dict(
            version=PLAN["base"],
            implementations={
                s: sha(Path(s))
                for s in [
                    "tools/vnext/features.py",
                    "tools/vnext/context.py",
                    "tools/vnext/graph.py",
                    "ml/features/network_sensor_v0_5.py",
                    "ml/experiments/v0_3_15_4/feature_v2.py",
                    "ml/experiments/b1317/study.py",
                    "ml/experiments/b2327/domain.py",
                ]
            },
            digests=PLAN["models"],
            native=PLAN["config"],
            thresholds=PLAN["thresholds"],
            calibration="Не проверена в L15",
            scores={
                "D1/R0/R2/R3": "Максимальная поддержка вредоносной гипотезы, решение многоступенчатое",
                "D0": "Константа",
                "D2/D3/D4": "models.joblib predict_proba[:,1]",
                "C5-R": "reconstructed.joblib predict_proba[:,1]",
                "D5": "Среднее абсолютное отклонение от центра после преобразования",
            },
            limits="Пилот. Контекст не входит в оценку. Нет подтверждения полноты или класса. Недоступные каналы в observations_manifest.",
        ),
    )
    for name, obj in files.items():
        (folder / (name + ".json")).write_bytes(encode(obj))
    with (folder / "decisions.jsonl").open("wb") as out:
        for row in answers:
            out.write(encode(row))
    index = {p.name: sha(p) for p in folder.iterdir()}
    (folder / "integrity.json").write_bytes(encode(index))
    root = sha(folder / "integrity.json")
    verify(folder, root)
    print(root, index["decisions.jsonl"], flush=True)
    return root


if __name__ == "__main__":
    t = time.monotonic()
    OUT.mkdir(exist_ok=True)
    require(shutil.disk_usage(OUT).free > 61 * 2**30, "space")
    with threadpool_limits(1):
        cache = OUT / (sys.argv[1] + ".jsonl")
        require(sys.argv[1].isalnum(), "name")
        unavailable = generate(cache)
        package(cache, OUT / sys.argv[1], sha(cache), unavailable)
    print(time.monotonic() - t, psutil.Process().memory_info().peak_wset)
