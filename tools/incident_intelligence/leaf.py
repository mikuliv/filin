"""Чтение наблюдаемых пакетов L15. Источник задаётся корнем, имена ограничены."""

from collections import Counter, defaultdict
from datetime import datetime, UTC
from hashlib import sha256
from pathlib import Path
import io, json, struct, sys, subprocess
from .identity import check, digest, encode
from .evidence import bound_source, assess_claim, link_sessions

PINS = json.loads(Path(__file__).with_name("leaf_seals.json").read_bytes())
PATHS = {
    "source": "events/vsource",
    "normal": "events/vnormal",
    "context": "sets/vcontext",
}
FIELDS = {
    "app": ("method", "peer", "size", "status"),
    "http": ("method", "status_code"),
    "conn": ("orig_bytes", "resp_bytes"),
}
ADDR = ("id.orig_h", "id.orig_p", "id.resp_h", "id.resp_p")


def package(root, run, category):
    pin = PINS[run][category]
    folder = root / (PATHS[category] + run)

    def read(name):
        p = folder / name
        check(
            all(
                not x.is_symlink() and not x.is_junction()
                for x in (p, folder, folder.parent, root)
            ),
            "link",
        )
        check(p.is_file() and p.stat().st_size <= 16000000, "missing or oversized file")
        return p.read_bytes()

    raw = read("manifest")
    check(read("seal").decode() == pin and bound_source(raw, pin) == "VERIFIED", "seal")
    m = json.loads(raw)
    check(
        (m["format"], m["category"], m["run"]) == ("leaf-pilot/2", category, run),
        "campaign",
    )
    allowed = {
        "source": {
            k + i
            for k in ("app", "http", "conn", "pcap", "loop", "tapws")
            for i in "01"
        },
        "normal": {"events"},
        "context": {"services"},
    }[category]
    check(set(m["hashes"]) <= allowed, "source name")
    files = {}
    for name, h in m["hashes"].items():
        data = read(name)
        check(bound_source(data, h) == "VERIFIED", "file digest")
        files[name] = data
    return m, files


def primary(source, data):
    if source.startswith(("pcap", "loop")):
        import dpkt
    if source.startswith("pcap"):
        times = [t for t, _ in dpkt.pcap.Reader(io.BytesIO(data))]
        yield None, dict(first=min(times), last=max(times), packets=len(times)), {}
        return
    if source.startswith("loop"):
        check(data[:4] == bytes.fromhex("d4c3b2a1"), "pcap")
        pos = 24
        while pos < len(data):
            sec, usec, n, _ = struct.unpack_from("<IIII", data, pos)
            line = data[pos : pos + 16 + n]
            check(len(line) == 16 + n, "packet size")
            ip = dpkt.ethernet.Ethernet(line[16:]).data
            udp = ip.data
            if isinstance(udp, dpkt.udp.UDP) and bytes((127, 0, 0, 11)) in (
                ip.src,
                ip.dst,
            ):
                dns = dpkt.dns.DNS(udp.data)
                payload = dict(
                    offset=pos,
                    ts=sec + usec / 1e6,
                    src=udp.sport,
                    dst=udp.dport,
                    id=dns.id,
                    name=dns.qd[0].name,
                    answers=len(dns.an),
                    rcode=dns.rcode,
                    response=bool(dns.qr),
                )
                yield pos, dict(
                    payload=payload,
                    domain="capture",
                    chain=["libpcap", "dns/1"],
                    source_record_id=sha256(line).hexdigest(),
                    order="UNKNOWN",
                ), {}
            pos += 16 + n
        return
    pos = 0
    kind = source[:-1]
    for line in data.splitlines(keepends=True):
        row = json.loads(line)
        keys = FIELDS[kind] + (() if kind == "app" else ADDR)
        yield pos, dict(
            payload={k: row[k] for k in keys if k in row},
            domain="server" if kind == "app" else "capture",
            chain=["jsonl/1", "projection/1"],
            source_record_id=sha256(line).hexdigest(),
            event_time=datetime.fromtimestamp(row["ts"], UTC).isoformat(),
            order="UNKNOWN",
        ), row
        pos += len(line)


def verified(root, run):
    m, files = package(root, run, "source")
    normal, data = package(root, run, "normal")
    context, services = package(root, run, "context")
    check(normal["parents"]["source"] == PINS[run]["source"], "parent")
    for k in ("start", "end", "environment"):
        check(normal[k] == m[k] == context[k], "scope")
    rows = json.loads(data["events"])
    lookup = {(e["source"], e.get("record_offset")): e for e in rows}
    check(len(rows) == normal["records"] == len(lookup), "duplicates")
    verified_rows = []
    for source, raw in files.items():
        if source.startswith("tapws"):
            continue
        for offset, fields, line in primary(source, raw):
            event = lookup.pop((source, offset))
            expected = dict(fields, source=source, sha256=m["hashes"][source])
            if offset is not None:
                expected["record_offset"] = offset
            check(
                encode(event) == encode(expected), f"projection {run} {source} {offset}"
            )
            if source.startswith("http"):
                line = dict(line, projected_status=event["payload"]["status_code"])
            line = dict(
                line,
                record_id=event.get("source_record_id"),
                event_time=event.get("event_time"),
            )
            verified_rows.append(
                (digest([run, source, offset, event]), source, offset, line)
            )
    check(not lookup, "unresolved event")
    instances = json.loads(services["services"])
    check(
        len(instances) == context["records"]
        and len({x["instance"] for x in instances}) == len(instances),
        "context",
    )
    check(
        all(
            datetime.fromisoformat(x["observed"]) <= datetime.fromisoformat(m["end"])
            for x in instances
        ),
        "future snapshot",
    )
    return m, verified_rows, instances


def match_key(row):
    if "peer" in row:
        return (row["peer"], row["port"], row["method"], row["path"], row["status"])
    return (
        row["id.orig_h"],
        row["id.orig_p"],
        row["method"],
        row["uri"],
        row["status_code"],
    )


def check_claims(run, rows, errors, sessions):
    observed = sum(
        r["status_code"] >= 400 for _, src, _, r in rows if src.startswith("http")
    )
    claims = [
        dict(
            kind="count",
            subject=run,
            action="HTTP",
            object="status>=400",
            value=len(errors),
            recount=observed,
            refs=errors,
            rule="Zeek HTTP",
            status=assess_claim(
                "count",
                len(errors),
                observed,
                errors or [PINS[run]["source"]],
                coverage=True,
            ),
            limitation="Только доступные записи Zeek, без вывода об отсутствии иной активности",
        )
    ]
    grouped = defaultdict(list)
    for k, item in sessions.items():
        if item["group"]:
            grouped[item["group"]].append(k)
    for group, refs in sorted(grouped.items()):
        claims.append(
            dict(
                kind="hypothesis",
                subject=group,
                action="session",
                object=run,
                refs=refs,
                rule="HTTP login/logout",
                status=assess_claim("hypothesis", True, None, refs),
                limitation="Связь транзакций не удостоверяет пользователя или задачу",
            )
        )
    return claims


def view(run, rows, services, mode):
    check(mode in ("A", "B", "C", "D"), "unknown mode")
    use_app = mode in "BD"
    context = mode in "CD"
    app = defaultdict(list)
    requests = Counter()
    conns = {}
    ips = defaultdict(set)
    snapshots = {}
    if context:
        for service in services:
            snapshots[service["instance"]] = service["observed"]
            for address in service["ips"]:
                ips[address].add(service["instance"])
    for key, source, _, r in rows:
        if source.startswith("app") and use_app:
            app[match_key(r)].append(key)
        if source.startswith("http") and use_app:
            requests[match_key(r)] += 1
        if source.startswith("conn"):
            uid = (source[-1], r["uid"])
            check(uid not in conns, "duplicate connection")
            conns[uid] = (key, tuple(r[k] for k in ADDR))
    endpoints = {}
    events = []
    sequences = defaultdict(list)
    matched = set()
    errors = []
    for key, source, _, r in rows:
        if not source.startswith("http"):
            continue
        cid, addr = conns[source[-1], r["uid"]]
        check(addr == tuple(r[k] for k in ADDR), "connection")
        endpoint = digest([run, *addr[2:]])
        targets = sorted(ips.get(addr[2], ()))
        endpoints[endpoint] = dict(
            instances=targets,
            status=(
                "CONFLICTING"
                if len(targets) > 1
                else "CANDIDATE" if targets else "UNRESOLVED"
            ),
        )
        other = None
        if use_app:
            k = match_key(r)
            if requests[k] == len(app[k]) == 1:
                other = app[k][0]
                matched.add(other)
        if r["projected_status"] >= 400:
            errors.append(key)
        boundary = None
        if r["method"] == "POST" and 200 <= r["status_code"] < 300:
            boundary = {"/login": "login", "/logout": "logout"}.get(r["uri"])
        events.append(
            dict(
                id=key,
                connection=cid,
                endpoint=endpoint,
                method=r["method"],
                status=r["status_code"],
                scope=endpoint,
                depth=r["trans_depth"],
                boundary=boundary,
                client=digest([run, addr[0]]),
                application_candidate=other,
                order="UNKNOWN",
            )
        )
        sequences[cid].append(key)
    sessions = link_sessions(events)
    counts = Counter(x["status"] for x in endpoints.values())
    claims = check_claims(run, rows, errors, sessions)
    return dict(
        snapshots=snapshots,
        endpoints=endpoints,
        events=events,
        connections=sequences,
        sessions=sessions,
        claims=claims,
        summary=dict(
            hypotheses=sum(x["kind"] == "hypothesis" for x in claims),
            http=len(events),
            connections=len(sequences),
            clients=len({x["client"] for x in events}),
            endpoints=len(endpoints),
            states=counts,
            app_links=len(matched),
            app_unlinked=sum(map(len, app.values())) - len(matched),
            errors=len(errors),
            unknown=sum(x["status"] == "UNKNOWN" for x in sessions.values()),
        ),
    )


def freeze(root, out):
    check(
        not subprocess.check_output(
            ["git", "status", "--porcelain", "--", "tools/incident_intelligence"]
        ),
        "uncommitted source",
    )
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    out.mkdir(exist_ok=False)
    hashes = {}
    for run in PINS:
        m, rows, services = verified(root, run)
        cases = {mode: view(run, rows, services, mode) for mode in "ABCD"}
        locators = {
            key: dict(
                source=src,
                offset=offset,
                sha256=m["hashes"][src],
                record_id=r["record_id"],
                time=r["event_time"],
            )
            for key, src, offset, r in rows
        }
        for case in cases.values():
            for claim in case["claims"]:
                claim.update(
                    window=[m["start"], m["end"]],
                    source=PINS[run]["source"],
                    against=[],
                )
        record = dict(
            run=run,
            start=m["start"],
            end=m["end"],
            pins=PINS[run],
            sources=locators,
            missing=m["missing"],
            limitations=m["limitations"],
            views=cases,
        )
        raw = (encode(record) + "\n").encode()
        (out / (run + ".json")).write_bytes(raw)
        hashes[run] = sha256(raw).hexdigest()
        print(run, len(rows), encode(cases["D"]["summary"]))
    manifest = dict(
        files=hashes,
        lab_revision="64ad17f342f6915e184ab0a295c70112d4bb2ee4",
        revision=revision,
        configuration=dict(
            A="network",
            B="network+app",
            C="network+snapshot",
            D="network+app+snapshot",
            session="POST login/logout 2xx, unique trans_depth within scoped connection",
            application="unique peer/port/method/path/status",
            identity="snapshot only",
            time="UNKNOWN",
        ),
        excluded=["reference", "tasks", "session labels", "L16–L20"],
        status="PILOT / DEVELOPMENT",
    )
    check(
        revision
        == subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip(),
        "revision changed",
    )
    (out / "manifest.json").write_text(encode(manifest), encoding="utf8")


if __name__ == "__main__":
    freeze(Path(sys.argv[1]), Path(sys.argv[2]))
