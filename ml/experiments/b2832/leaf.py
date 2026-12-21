"""Чтение только трёх открытых проекций L15. Пути из JSON не используются."""

from collections import Counter
from datetime import datetime, UTC
from pathlib import Path
import hashlib, json, re, struct
import os
import dpkt

DOC = Path("docs/research/b2832")
ROOT = Path(os.environ.get("FILIN_RESEARCH_ROOT", "../Filin-Research"))
OUT = Path("../Filin-Experiments/B2832")
PLAN = json.loads((DOC / "protocol.json").read_bytes())
RUNS = "check03 check04 pair42 pair43 pair44 pair45 pilot01 pilot02 office01".split()
LOC = {"normal": "events", "source": "events", "context": "sets"}
FIELDS = "id.orig_h id.resp_h id.orig_p id.resp_p method status_code orig_bytes resp_bytes status size peer".split()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def package(root, run, kind):
    require(run in RUNS and kind in LOC, "scope")
    folder = root / LOC[kind] / ("v" + kind + run)

    def take(name):
        p = folder / name
        require(
            p.resolve(strict=True)
            == root.resolve(strict=True) / LOC[kind] / folder.name / name
            and p.stat().st_nlink == 1,
            "path",
        )
        return p.read_bytes()

    raw = take("manifest")
    require(digest(raw) == take("seal").decode() == PLAN["runs"][run][kind], "seal")
    m = json.loads(raw)
    require(
        (m["category"], m["format"], m["run"]) == (kind, "leaf-pilot/2", run),
        "identity",
    )
    names = {
        "normal": {"events"},
        "context": {"services"},
        "source": {
            k + i for k in ["pcap", "tapws", "app", "http", "conn"] for i in "01"
        },
    }[kind]
    if kind == "source" and run.startswith(("office", "pilot")):
        names.update(["loop0", "loop1"])
    require(set(m["hashes"]) == names, "allowlist")
    data = {k: take(k) for k in sorted(names)}
    require({k: digest(v) for k, v in data.items()} == m["hashes"], "digest")
    return m, data


def packets(data):
    require(data[:4] == b"\xd4\xc3\xb2\xa1", "pcap")
    pos = 24
    while pos < len(data):
        sec, us, n, total = struct.unpack_from("<4I", data, pos)
        block = data[pos : pos + 16 + n]
        require(n == total and len(block) == n + 16 and us < 1000000, "truncated")
        yield pos, sec + us / 1e6, block
        pos += len(block)


def projection(name, data):
    base = dict(source=name, sha256=digest(data))
    if name.startswith("pcap"):
        stamps = [t for _, t, _ in packets(data)]
        yield base | dict(
            packets=len(stamps), first=min(stamps), last=max(stamps)
        ), None
        return
    base.update(
        domain="server" if name.startswith("app") else "capture", order="UNKNOWN"
    )
    if name.startswith("loop"):
        for off, t, block in packets(data):
            ip = dpkt.ethernet.Ethernet(block[16:]).data
            if (
                not isinstance(ip, dpkt.ip.IP)
                or ip.p != 17
                or b"\x7f\0\0\x0b" not in (ip.src, ip.dst)
            ):
                continue
            u = ip.data
            d = dpkt.dns.DNS(u.data)
            if len(d.qd) != 1:
                continue
            payload = dict(
                offset=off,
                ts=t,
                src=u.sport,
                dst=u.dport,
                name=d.qd[0].name,
                id=d.id,
                response=bool(d.qr),
                rcode=d.rcode,
                answers=len(d.an),
            )
            yield base | dict(
                record_offset=off,
                source_record_id=digest(block),
                chain=["libpcap", "dns/1"],
                payload=payload,
            ), payload
        return
    off = 0
    for line in data.splitlines(keepends=True):
        x = json.loads(line)
        stamp = datetime.fromtimestamp(x["ts"], UTC).isoformat()
        row = base | dict(
            record_offset=off,
            source_record_id=digest(line),
            event_time=stamp,
            chain=["jsonl/1", "projection/1"],
            payload={k: x[k] for k in FIELDS if k in x},
        )
        yield row, x
        off += len(line)


def key(x):
    if "peer" in x:
        return x["peer"], x["port"], x["method"], x["path"], x["status"]
    return x["id.orig_h"], x["id.orig_p"], x["method"], x["uri"], x["status_code"]


def check_rows(raw, normal, start, end):
    indexed = {}
    for row in normal:
        k = row["source"], row.get("record_offset")
        require(k not in indexed, "duplicate")
        indexed[k] = row
    logs = {}
    for name, data in raw.items():
        if name.startswith("tap"):
            continue
        logs[name] = []
        for row, x in projection(name, data):
            off = row.get("record_offset")
            require(indexed.pop((name, off), None) == row, "offset or projection")
            if x is None:
                require(start <= row["first"] <= row["last"] <= end, "bounds")
                continue
            require(start <= x["ts"] <= end, "time")
            logs[name].append(x | dict(offset=off, log=name))
    require(not indexed, "unlinked")
    return logs


def load(run, root=ROOT):
    m, raw = package(root, run, "source")
    n, events = package(root, run, "normal")
    c, services = package(root, run, "context")
    require(
        all(m[k] == n[k] == c[k] for k in ("environment", "start", "end", "quality")),
        "campaign",
    )
    require(
        m["parents"] == m["hashes"]
        and n["parents"] == {"source": PLAN["runs"][run]["source"]}
        and re.fullmatch("[a-f0-9]{64}", c["parents"]["snapshot"]),
        "parent",
    )
    start, end = [datetime.fromisoformat(m[k]).timestamp() for k in ("start", "end")]
    normal = json.loads(events["events"])
    ctx = json.loads(services["services"])
    require(
        len(normal) == n["records"]
        and sum(x.get("packets", 1) for x in normal) == m["records"]
        and len(ctx) == c["records"],
        "count",
    )
    logs = check_rows(raw, normal, start, end)
    ips = [ip for obj in ctx for ip in obj["ips"]]
    require(
        len(ips) == len(set(ips))
        and all(
            datetime.fromisoformat(x["observed"]).timestamp() <= start for x in ctx
        ),
        "snapshot",
    )
    stats = dict(
        seconds=end - start,
        source=m,
        normalRows=len(normal),
        context=c,
        channels={},
        records={k: len(v) for k, v in logs.items() if not k.startswith("pcap")},
    )
    http = logs["http0"] + logs["http1"]
    apps = logs["app0"] + logs["app1"]
    require(Counter(map(key, http)) == Counter(map(key, apps)), "server match")
    stats["matched"] = len(apps)
    stats["normal"] = n
    app_keys = set(map(key, apps))
    stats["uniqueAppKeys"] = len(app_keys)
    stats["contextHits"] = sum(x["id.resp_h"] in ips for x in http)
    stats["jointHits"] = sum(x["id.resp_h"] in ips and key(x) in app_keys for x in http)
    for i in "01":
        h, flows = logs["http" + i], logs["conn" + i]
        byid = {x["uid"]: x for x in flows}
        require(
            h
            and len(byid) == len(flows)
            and set(byid) == {x["uid"] for x in h}
            and len({(x["uid"], x["trans_depth"]) for x in h}) == len(h),
            "uid",
        )
        require(len({x["id.orig_h"] for x in h}) == 1, "station")
        for x in h:
            y = byid[x["uid"]]
            require(
                all(x[k] == y[k] for k in FIELDS[:4])
                and y["proto"] == "tcp"
                and y["ts"] <= x["ts"] <= y["ts"] + y["duration"] + 1e-6 <= end,
                "tcp",
            )
        summary = next(x for x in normal if x["source"] == "pcap" + i)
        tap = [int(v) for v in re.findall(rb"(?m)^(\d+) ", raw["tapws" + i])]
        require(
            len(tap) >= 3
            and tap[0] == summary["packets"]
            and tap[2] == m["quality"]["drops"] == 0
            and not any(tap[3:]),
            "capture",
        )
        stats["channels"][i] = dict(
            summary,
            tap=tap,
            queries=(
                sum(not x["response"] for x in logs.get("loop" + i, []))
                if "loop" + i in logs
                else None
            ),
            missed=sum(x["missed_bytes"] for x in flows),
        )
    return stats, logs
