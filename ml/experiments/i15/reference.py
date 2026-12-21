"""I3. Независимые связи по журналам клиента, Zeek и приложений."""

import json
from .audit import (
    ROOT,
    RUNS,
    read,
    require,
    digest,
    stamp,
    unique,
    Counter,
    defaultdict,
)
from .metrics import candidates


def check_interval(start, end, previous, limit):
    require(previous <= start <= end <= limit, "parallel or outside")


def reference(run, a, folder=None):
    require(run in RUNS, "run")
    f = folder or ROOT / "archives" / ("vreference" + run)

    def take(k):
        p = f / k
        require(
            p.resolve(strict=True) == f.absolute() / k and p.stat().st_nlink == 1,
            "path",
        )
        return p.read_bytes()

    raw = take("manifest")
    seal = digest(raw)
    require(take("seal").decode() == seal, "seal")
    m = json.loads(raw)
    require(
        m["format"] == "leaf-pilot/2"
        and m["category"] == "reference"
        and m["run"] == run
        and all(
            m[k] == a["source"][k] for k in ("environment", "start", "end", "quality")
        ),
        "reference identity",
    )
    names = ("bindings", "tasks", "plan")
    payload = {k: take(k) for k in names}
    require(
        {k: digest(payload[k]) for k in names} == m["hashes"]
        and m["parents"]["bindings"] == m["hashes"]["bindings"],
        "reference digest",
    )
    bindings, tasks, plan = [json.loads(payload[k]) for k in names]
    require(len(tasks) == m["records"] == len(plan) == len(bindings), "records")
    unique(x["action_id"] for x in tasks)
    actors = {}
    units = {}
    stations = {}
    last = {}
    for x, p, b in zip(tasks, plan, bindings, strict=True):
        require(
            all(x[k] == v for k, v in p.items())
            and x["run_id"] == run
            and x["planned_action"] == x["executed_action"] == x["action"]
            and x["action_status"] == "completed"
            and x["application_result"]
            and x["session"] == x["task_id"],
            "execution",
        )
        w = x["workstation"]
        require(
            (b["start"], b["end"], b["actor"], b["workstation"])
            == (x["start_time"], x["end_time"], x["actor"], w),
            "binding",
        )
        start, end = stamp(b["start"]), stamp(b["end"])
        check_interval(start, end, last.get(w, stamp(m["start"])), stamp(m["end"]))
        last[w] = end
        require(
            stations.setdefault(w, b["instance"]) == b["instance"]
            and actors.setdefault(x["actor"], (w, x["client"], x["role"]))
            == (w, x["client"], x["role"]),
            "actor",
        )
        units.setdefault(x["session"], len(units))
        x["unit"] = units[x["session"]]
    require(
        all(
            len({x[k] for x in tasks}) == 1 for k in ("campaign_id", "organization_id")
        ),
        "campaign",
    )
    require(
        len(stations)
        == len(set(stations.values()))
        == len(actors)
        == len({v[1] for v in actors.values()})
        == 2,
        "station proxy",
    )
    return tasks, dict(
        seal=seal,
        planned=len(plan),
        started=len(tasks),
        completed=len(tasks),
        users=len(actors),
        stations=len(stations),
        tasks=len(units),
        local=sum(not x["calls"] for x in tasks),
    )


def httpkey(x):
    return x["method"], x["uri"], x["status_code"], x["response_body_len"]


def match(run, a, logs):
    tasks, stat = reference(run, a)
    services = read(ROOT / "sets" / ("vcontext" + run) / "services")
    ips = {ip: x["instance"] for x in services for ip in x["ips"]}
    links = {}
    links_app = {}
    bounds = {}
    clients = {}
    for i in "01":
        h = sorted(
            [v for (k, _), v in logs.items() if k == "http" + i], key=lambda x: x["ts"]
        )
        station = "ws" + i
        ts = [(n, t) for n, t in enumerate(tasks) if t["workstation"] == station]
        require(
            len({t["client"] for _, t in ts}) == len({t["actor"] for _, t in ts}) == 1,
            "client",
        )
        client = ts[0][1]["client"]
        flows = [v for (k, _), v in logs.items() if k == "conn" + i]
        calls = defaultdict(list)
        cache = nav = resources = 0
        for n, t in ts:
            if t["action"] == "begin":
                addresses = t["application_result"]
                require(
                    all(
                        ips[ip] == t["service_instances"][k]
                        for k, ip in addresses.items()
                    ),
                    "instance",
                )
            for y in t["calls"]:
                if y.get("cache"):
                    cache += 1
                    continue
                if y.get("resource"):
                    app = "portal"
                    sig = ("GET", y["path"], 200, None)
                    resources += 1
                else:
                    app = y["app"]
                    sig = (y["method"], y["path"], y["status"], y["size"])
                    require(
                        stamp(t["start_time"]) <= y["ts"] <= stamp(t["end_time"])
                        and y["ms"] >= 0,
                        "call time",
                    )
                    nav += (
                        app == "portal"
                        and y["method"] == "GET"
                        and t["action"] != "health"
                    )
                calls[app, y["path"]].append((sig, n))
        clients[client] = dict(
            actions=len(ts),
            navigation=nav,
            initialNavigation=0,
            cache=cache,
            resources=resources,
            http=len(h),
            tcp=len(flows),
            sent=sum(x["orig_bytes"] for x in flows),
            received=sum(x["resp_bytes"] for x in flows),
            tcpSeconds=sum(x["duration"] for x in flows),
            actionSeconds=sum(
                stamp(t["end_time"]) - stamp(t["start_time"]) for _, t in ts
            ),
            start=stamp(ts[0][1]["start_time"]) - stamp(a["source"]["start"]),
        )
        before = True
        for _, t in ts:
            if t["action"] == "begin":
                before = True
            if t["action"] == "memo":
                before = False
            if before and t["action"] != "begin":
                clients[client]["initialNavigation"] += 1
        seen = defaultdict(list)
        ports = defaultdict(list)
        for y in h:
            app = y["host"].split(".")[0]
            require(addresses[app] == y["id.resp_h"], "target")
            seen[app, y["uri"]].append(y)
            ports[app, y["id.orig_h"], y["id.orig_p"]].append(y)
        require(set(calls) == set(seen), "client coverage")
        for key, rows in seen.items():
            left = [httpkey(y) for y in rows]
            right = [s for s, _ in calls[key]]
            if right[0][-1] is None:
                left = [s[:3] + (None,) for s in left]
            require(
                left == right
                and all(y["ts"] < z["ts"] for y, z in zip(rows, rows[1:])),
                "client sequence",
            )
            for y, ix, possible in zip(
                rows,
                candidates(left, right, True),
                candidates(left, right),
                strict=True,
            ):
                k = (y["log"], y["offset"])
                links[k] = calls[key][next(iter(ix))][1], key[0]
                bounds[k] = sorted(calls[key][j][1] for j in possible)
        for (app, ip, port), rows in ports.items():
            src = "app0" if app == "portal" else "app1"
            server = [
                x
                for (k, _), x in logs.items()
                if k == src and x["peer"] == ip and x["port"] == port
            ]
            rows.sort(key=lambda x: x["trans_depth"])
            require(
                len({x["uid"] for x in rows}) == 1
                and [x["trans_depth"] for x in rows] == list(range(1, len(rows) + 1)),
                "TCP",
            )
            for y, s in zip(rows, server, strict=True):
                require(
                    httpkey(y) == (s["method"], s["path"], s["status"], s["size"]),
                    "server order",
                )
                links_app[y["log"], y["offset"]] = (src, s["offset"])
    require(
        len(unique(links_app.values()))
        == len(links)
        == sum(k.startswith("app") for k, _ in logs),
        "bijection",
    )
    stat.update(
        clients=clients,
        confirmed=len({n for n, _ in links.values()}),
        http=len(links),
        uniqueWithoutRank=sum(len(v) == 1 for v in bounds.values()),
        multipleCalls=sum(
            n > 1 for n in Counter(n for n, _ in links.values()).values()
        ),
    )
    require(stat["confirmed"] + stat["local"] == len(tasks), "missing")
    return tasks, stat, links, links_app, bounds
