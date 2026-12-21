"""Отложенная оценка B и C. Прогнозы читаются только из закрытых на запись по процедуре пакетов."""

from collections import Counter, defaultdict
from itertools import combinations
from statistics import mean
import math, sys, shutil

from threadpoolctl import threadpool_limits
from ml.experiments.b1317.study import frozen, base
from .audit import (
    audit,
    B,
    OUT,
    DOC,
    PLAN,
    METHODS,
    read,
    require,
    encode,
    digest,
    stamp,
    leaf,
)
from .reference import match
from .metrics import pairs, exposure, rates, ratio


def reconstruction(v, loc, logs, tasks, links, server):
    truth = {k: (tasks[n]["unit"], app) for k, (n, app) in links.items()}
    users = {k: tasks[n]["actor"] for k, (n, _) in links.items()}
    task = {k: u for k, (u, _) in truth.items()}
    grouped = {}
    clients = {}
    endpoints = {}
    counts = Counter()
    reverse = defaultdict(set)
    forward = defaultdict(set)
    for e in v["events"]:
        k = loc[e["id"]]
        n, app = links[k]
        u = truth[k]
        s = v["sessions"][e["id"]]
        clients[k] = e["client"]
        endpoints[k] = e["endpoint"]
        g = s["group"]
        require(
            (s["status"], bool(g)) in [("UNKNOWN", False), ("HYPOTHESIS", True)],
            "session status",
        )
        grouped[k] = g
        if g:
            forward[g].add(u)
            reverse[u].add(g)
        candidate = e["application_candidate"]
        if candidate:
            counts["appCorrect" if loc[candidate] == server[k] else "appWrong"] += 1
        instances = v["endpoints"][e["endpoint"]]["instances"]
        if len(instances) == 1:
            counts[
                (
                    "snapshotCorrect"
                    if instances[0] == tasks[n]["service_instances"][app]
                    else "snapshotWrong"
                )
            ] += 1
        counts["http"] += 1
    counts.update(
        dict(
            clients=len(set(clients.values())),
            connections=len(v["connections"]),
            endpoints=len(v["endpoints"]),
            resolved=sum(len(e["instances"]) == 1 for e in v["endpoints"].values()),
            unknown=sum(not g for g in grouped.values()),
            hypotheses=len(forward),
            unsupported=sum(x["status"] == "unverifiable" for x in v["claims"]),
            precedes=sum(x["action"] == "PRECEDES" for x in v["claims"]),
        )
    )
    for k in ("clients", "connections", "endpoints", "unknown", "hypotheses", "http"):
        require(counts[k] == v["summary"][k], "summary")
    require(
        counts["appCorrect"] + counts["appWrong"] == v["summary"]["app_links"], "links"
    )
    status = {
        k: (
            "missing"
            if not g
            else (
                "wrong" if len(forward[g]) > 1 or len(reverse[truth[k]]) > 1 else "pure"
            )
        )
        for k, g in grouped.items()
    }
    by = {}
    for key in ("browser", "http", "portal", "files"):
        part = {
            k: u
            for k, u in truth.items()
            if key in (u[1], tasks[links[k][0]]["client"])
        }
        by[key] = pairs(part, grouped)
    return (
        dict(
            counts=counts,
            application=pairs(truth, grouped),
            userLevel=pairs(task, grouped),
            addressProxy=pairs(users, clients),
            endpointProxy=pairs({k: u[1] for k, u in truth.items()}, endpoints),
            strictUser=pairs(task, {}),
            by=by,
        ),
        status,
    )


def detail(run, source, model):
    a, logs, views, loc, windows = source
    tasks, stat, links, server, bounds = match(run, a, logs)
    counts = Counter(leaf.key(logs[k]) for k in links)
    stat["multiplicity"] = Counter(counts.values())
    stat["serverSingleton"] = sum(n == 1 for n in counts.values())
    stat["phaseSeconds"] = a["seconds"]
    stat["actionKinds"] = Counter(t["action"] for t in tasks)
    stat["distinctTasksPerTcp"] = Counter(
        len(
            {
                tasks[n]["unit"]
                for k, (n, _) in links.items()
                if logs[k]["uid"] == f["uid"] and k[0][-1] == f["log"][-1]
            }
        )
        for (src, _), f in logs.items()
        if src.startswith("conn")
    )
    for i in "01":
        ordered = [
            links[k][0]
            for k in sorted(
                (k for k in links if k[0] == "http" + i), key=lambda k: logs[k]["ts"]
            )
        ]
        require(ordered == sorted(ordered), "client order")
    modes = {}
    statuses = {}
    for mode, v in views.items():
        modes[mode], statuses[mode] = reconstruction(v, loc, logs, tasks, links, server)
    require(all(s == statuses["D"] for s in statuses.values()), "context grouping")
    stat["modes"] = modes
    for mode, v in views.items():
        require(
            (
                not any(e["application_candidate"] for e in v["events"])
                if mode in "AC"
                else all(
                    bool(e["application_candidate"])
                    == (counts[leaf.key(logs[loc[e["id"]]])] == 1)
                    for e in v["events"]
                )
            ),
            "candidate coverage",
        )
    stat.update(
        normalized=a["normalRows"],
        comparablePairs=0,
        inversions=0,
        missedByAction=Counter(),
        sessionActionCoverage=Counter(),
    )
    for k, (n, _) in links.items():
        if statuses["D"][k] == "missing":
            stat["missedByAction"][tasks[n]["action"]] += 1
    for v in views["D"]["claims"]:
        if v["kind"] == "hypothesis":
            for l, r in combinations(v["refs"], 2):
                left, right = loc[l], loc[r]
                if (
                    logs[left]["uid"] == logs[right]["uid"]
                    and links[left][0] != links[right][0]
                ):
                    stat["comparablePairs"] += 1
                    stat["inversions"] += int(
                        (logs[left]["trans_depth"] - logs[right]["trans_depth"])
                        * (links[left][0] - links[right][0])
                        < 0
                    )
    for n, t in enumerate(tasks):
        membership = [statuses["D"][k] for k, (j, _) in links.items() if j == n]
        stat["sessionActionCoverage"][
            (
                "local"
                if not membership
                else (
                    "outside"
                    if set(membership) == {"missing"}
                    else "partial" if "missing" in membership else "included"
                )
            )
        ] += 1
    rows = []
    grouped = {}
    target = []
    for o, d in windows:
        keys = [tuple(k) for k in o["offsets"] if k[0].startswith("http")]
        ns = sorted({links[k][0] for k in keys})
        units = sorted({tasks[n]["unit"] for n in ns})
        apps = sorted({links[k][1] for k in keys})
        clients = {tasks[n]["client"] for n in ns}
        require(
            len(clients) == 1 and len({tasks[n]["actor"] for n in ns}) == 1, "client"
        )
        client = next(iter(clients))
        states = {statuses["D"][k] for k in keys}
        state = (
            "missing"
            if "missing" in states
            else "wrong" if "wrong" in states else "pure"
        )
        row = dict(
            run=run,
            id=o["id"],
            kind=o["kind"],
            actions=ns,
            units=units,
            client=client,
            apps=apps,
            state=state,
            allOutside=states == {"missing"},
            flag=o["q"]["flag"],
            crosses=o["crosses"],
            withoutRank=any(len(bounds[k]) > 1 for k in keys),
            possibleUnits=sorted({tasks[n]["unit"] for k in keys for n in bounds[k]}),
            certainUnits=sorted(
                {
                    tasks[bounds[k][0]]["unit"]
                    for k in keys
                    if len({tasks[n]["unit"] for n in bounds[k]}) == 1
                }
            ),
            methods={k: v["state"] for k, v in d.items()},
        )
        rows.append(row)
        if o["kind"] in ("session", "session_http"):
            require(
                len(units) == 1
                and set(keys)
                == {k for k, (n, _) in links.items() if tasks[n]["unit"] == units[0]},
                "session boundary",
            )
            grouped[o["kind"], units[0]] = (o, d, client)
        if o["target"]:
            require(
                [logs[k]["uri"] for k in keys] == ["/old", "/missing", "/docs"]
                and logs[keys[1]]["status_code"] == 404,
                "triple",
            )
            require(
                [tasks[n]["action"] for n in ns] == ["old", "missing", "docs"]
                and len(units) == 1,
                "404",
            )
            target.append((units[0], d["D2"]["score"]))
    require(
        len(set(u for u, _ in target)) == len(target) == stat["tasks"], "sequence count"
    )
    for client, c in stat["clients"].items():
        selected = [
            d
            for (kind, _), (o, d, cl) in grouped.items()
            if kind == "session_http" and cl == client
        ]
        c["scores"] = {k: mean(d[k]["score"] for d in selected) for k in ("D2", "D3")}
        c["answers"] = {
            k: Counter(d[k]["state"] for d in selected) for k in ("R2", "R3")
        }
    stat["sessionProfile"] = [
        dict(
            unit=u,
            triple=s,
            http=grouped["session_http", u][1]["D2"]["score"],
            full=(
                grouped["session", u][1]["D2"]["score"]
                if ("session", u) in grouped
                else None
            ),
        )
        for u, s in target
    ]
    if run.startswith("pair"):
        routes = defaultdict(list)
        for t in tasks:
            routes[t["client"]].append(
                [
                    (x["method"], x["path"], x["status"])
                    for x in t["calls"]
                    if not x.get("resource")
                ]
            )
        require(routes["browser"] == routes["http"], "route mismatch")
    stat["tcp"] = explain(grouped, model)
    return (
        stat,
        rows,
        dict(
            run=run,
            events=[
                dict(
                    key=k,
                    action=n,
                    unit=tasks[n]["unit"],
                    app=app,
                    server=server[k],
                    withoutOrder=bounds[k],
                    group=statuses["D"][k],
                )
                for k, (n, app) in links.items()
            ],
        ),
    )


def explain(grouped, model):
    out = []
    for (kind, u), (x, d, client) in grouped.items():
        if kind != "session":
            continue
        y, e, _ = grouped["session_http", u]
        require(
            [k for k in x["offsets"] if k[0].startswith("http")] == y["offsets"],
            "not paired",
        )
        z = model[0].transform(base.matrix([x, y]))
        parts = z * model[1].coef_[0]
        for p, original in zip(parts, (d, e)):
            require(
                abs(
                    1 / (1 + math.exp(-sum(p) - model[1].intercept_[0]))
                    - original["D2"]["score"]
                )
                < 1e-8,
                "logit",
            )
        fields = {
            k: dict(
                value=x["v"][k],
                fill=float(model[0][0].statistics_[j]),
                delta=float(parts[1, j] - parts[0, j]),
            )
            for j, k in enumerate(PLAN["features"])
            if x["v"][k] != y["v"][k]
        }
        require(all(y["v"][k] is None for k in fields), "additional change")
        out.append(
            dict(
                unit=u,
                client=client,
                fields=fields,
                changed=d["D2"]["state"] != e["D2"]["state"],
                duration=[
                    stamp(o["window"]["end"]) - stamp(o["window"]["start"])
                    for o in (x, y)
                ],
            )
        )
    return out


def category(x, s):
    if s in ("inapplicable", "error"):
        return 8
    if s == "abstain":
        return 7
    if x["state"] == "missing":
        return 5
    if x["state"] == "ambiguous":
        return 6
    return 1 + 2 * int(x["state"] == "wrong") + int(s == "positive")


def metrics(rows, hours, tasks, users, method):
    result = rates([x["methods"][method] for x in rows], hours)
    positives = [x for x in rows if x["methods"][method] == "positive"]

    def affected(field):
        return exposure([(x["run"], u) for u in x[field]] for x in positives)

    actions = affected("actions")
    units = affected("units")
    touched = len({(x["run"], x["client"]) for x in positives})
    n = len(positives)
    valid = result["accepted"] > 0
    result.update(
        taskBoundsWithoutOrder=[
            len(affected(k)) for k in ("certainUnits", "possibleUnits")
        ],
        unusable=0,
        affectedTasks=len(units),
        affectedSessions=len(units),
        affectedActions=len(actions),
        affectedUsers=touched,
        userRate=ratio(touched, users) if valid else None,
        affectedRuns=len({x["run"] for x in positives}),
        signalsPerTask=ratio(n, tasks) if valid else None,
        signalsPerSession=ratio(n, tasks) if valid else None,
        taskRate=ratio(len(units), tasks) if valid else None,
        taskMultiplicity=Counter(units.values()),
        actionMultiplicity=Counter(actions.values()),
        oneAction=sum(len(x["actions"]) == 1 for x in positives),
        mixedTasks=sum(len(x["units"]) > 1 for x in positives),
        mixedApps=sum(len(x["apps"]) > 1 for x in positives),
        outside=sum(x["allOutside"] for x in positives),
        joint=Counter(category(x, x["methods"][method]) for x in rows),
        ambiguousWithoutRank=sum(x["withoutRank"] for x in positives),
    )
    return result


def summarize(stats, rows):
    out = {}
    old = read(B / "results.json")["series"]
    for kind, ref in old.items():
        part = [x for x in rows if x["kind"] == kind]

        def summarize_set(selected, runs):
            hours = sum(stats[r]["phaseSeconds"] for r in runs) / 3600
            tasks = sum(stats[r]["tasks"] for r in runs)
            users = sum(stats[r]["users"] for r in runs)
            return {k: metrics(selected, hours, tasks, users, k) for k in METHODS}

        all_methods = summarize_set(part, stats)
        for k, x in all_methods.items():
            require(
                +Counter(x["states"]) == Counter(ref["methods"][k]["states"])
                and x["n"] == ref["n"],
                "B32",
            )
        runs = {
            r: summarize_set([x for x in part if x["run"] == r], [r]) for r in stats
        }
        slices = {}
        for field in ("client", "apps", "flag", "crosses"):
            by = defaultdict(list)
            for x in part:
                by[str(x[field]) if field != "apps" else "+".join(x[field])].append(x)
            slices[field] = {
                k: dict(
                    n=len(v),
                    states={m: Counter(x["methods"][m] for x in v) for m in METHODS},
                )
                for k, v in by.items()
            }
        out[kind] = dict(
            all=all_methods,
            noOffice=summarize_set(
                [x for x in part if x["run"] != "office01"], set(stats) - {"office01"}
            ),
            runs=runs,
            slices=slices,
        )
    return out


def pooled(stats, mode, field, subset=None):
    total = Counter()
    for s in stats.values():
        x = s["modes"][mode][field]
        if subset:
            x = x[subset]
        total.update({k: v for k, v in x.items() if type(v) == int})
    if field != "counts":
        t, p, n = total["tp"], total["fp"], total["fn"]
        total = dict(total)
        total.update(
            dict(
                precision=ratio(t, t + p),
                recall=ratio(t, t + n),
                f1=ratio(2 * t, 2 * t + p + n),
                falseMerge=ratio(p, t + p),
                falseSplit=ratio(n, t + n),
                coverage=ratio(total["assigned"], total["events"]),
            )
        )
    return dict(total)


def public_summary(report, hashes):
    # Не публикуем ссылки на действия, точные времена отдельных задач или закрытые идентификаторы.
    from .audit import BH, CH

    compact = dict(
        B=BH,
        Czip=CH,
        hashes=hashes,
        **{k: report[k] for k in ("opening", "C", "by", "noOffice")}
    )
    compact["runs"] = {}
    for r, s in report["runs"].items():
        row = {
            k: v for k, v in s.items() if k not in ("sessionProfile", "tcp", "modes")
        }
        row["C"] = s["modes"]["D"]["application"]
        row["counts"] = s["modes"]["D"]["counts"]
        row["changed"] = Counter(x["client"] for x in s["tcp"] if x["changed"])
        row["triples"] = dict(
            n=len(s["sessionProfile"]),
            positive=sum(x["triple"] >= 0.5 for x in s["sessionProfile"]),
            mean=mean(x["triple"] for x in s["sessionProfile"]),
        )
        compact["runs"][r] = row
    compact["series"] = {}
    for k, s in report["series"].items():
        compact["series"][k] = dict(
            all=s["all"],
            slices=s["slices"],
            noOffice={m: x["states"] for m, x in s["noOffice"].items()},
            runs={
                r: {m: x["states"] for m, x in v.items()} for r, v in s["runs"].items()
            },
        )
    return compact


def run(name):
    require(name.isalnum() and shutil.disk_usage(OUT).free > 61 * 2**30, "destination")
    data = audit()
    opening = read(OUT / "opening.json")
    require(
        opening["protocol"]
        == (OUT / "protocol.sha").read_text().strip()
        == "1cdf6dc6142ef2c39835b77d1b4047b8aff2c1c6",
        "gate",
    )
    require(
        digest((DOC / "protocol.json").read_bytes().replace(b"\r\n", b"\n"))
        == "6e2d67247ba6f6846ff235f4ca202d6dac91ad5c8e378b1642a73d2492f4a786",
        "protocol",
    )
    folder = OUT / name
    folder.mkdir()
    stats = {}
    rows = []
    model = frozen()["D2"]
    with (folder / "links.jsonl").open("xb") as f:
        for r, d in data.items():
            stats[r], part, links = detail(r, d, model)
            rows.extend(part)
            f.write(encode(links))
    (folder / "windows.jsonl").write_bytes(b"".join(map(encode, rows)))
    report = dict(
        opening=opening,
        runs=stats,
        series=summarize(stats, rows),
        C={
            mode: {
                k: pooled(stats, mode, k)
                for k in (
                    "counts",
                    "application",
                    "userLevel",
                    "addressProxy",
                    "endpointProxy",
                    "strictUser",
                )
            }
            for mode in "ABCD"
        },
        by={
            k: pooled(stats, "D", "by", k)
            for k in ["browser", "http", "portal", "files"]
        },
        noOffice=pooled(
            {r: s for r, s in stats.items() if r != "office01"}, "D", "application"
        ),
    )
    (folder / "results.json").write_bytes(encode(report))
    hashes = {p.name: digest(p.read_bytes()) for p in sorted(folder.iterdir())}
    import json

    (folder / "summary.json").write_text(
        json.dumps(
            public_summary(report, hashes),
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
            allow_nan=False,
        )
        + "\n",
        encoding="utf8",
        newline="\n",
    )
    hashes["summary.json"] = digest((folder / "summary.json").read_bytes())
    (folder / "manifest.json").write_bytes(encode(hashes))
    print(hashes)


if __name__ == "__main__":
    with threadpool_limits(1):
        run(sys.argv[1])
