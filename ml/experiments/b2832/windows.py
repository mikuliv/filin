"""Окна одного сенсора. Полный поток учитывается один раз в каждом разбиении."""

from collections import defaultdict, Counter
from tempfile import TemporaryDirectory
import json
from ml.experiments.b1317.observations import lab, b, vector
from ml.experiments.b1822.archive import trace
from ml.experiments.b2327.decision import HTTP, FLOW
from .leaf import ROOT, Path, datetime, require, PLAN


def windows(logs, i, start, excluded):
    h = sorted(logs["http" + i], key=lambda x: (x["ts"], x["offset"]))
    groups = defaultdict(list)
    sessions = []
    for x in h:
        groups[x["uid"]].append(x)
        if x["uri"] == "/login" and (
            not sessions or sessions[-1][-1]["uri"] != "/login"
        ):
            sessions.append([])
        require(sessions, "session start")
        sessions[-1].append(x)
    flows = {x["uid"]: x for x in logs["conn" + i]}
    bins = defaultdict(list)
    for j, (uid, rows) in enumerate(groups.items()):
        f = flows[uid]
        yield "uid", str(j), [f], rows
        bins[int((f["ts"] + f["duration"] - start) // 30)].append(f)
    for k, fs in sorted(bins.items()):
        yield "fixed", str(k), fs, [x for f in fs for x in groups[f["uid"]]]
    counts = Counter(u for s in sessions for u in {x["uid"] for x in s})
    for j, s in enumerate(sessions):
        require(s[-1]["uri"] == "/logout", "session end")
        ids = sorted({x["uid"] for x in s})
        if all(counts[u] == 1 for u in ids):
            yield "session", str(j), [flows[u] for u in ids], s
        else:
            excluded.append([i, j, "shared_uid"])
        yield "session_http", str(j), [], s
        for k in range(len(s) - 2):
            yield "triple", f"{j}.{k}", [], s[k : k + 3]


def clean(x):
    return {k: v for k, v in x.items() if k not in ("log", "offset")}


def event(x, seq, ref, domain, end):
    src, dst, port = x["id.orig_h"], x["id.resp_h"], x["id.resp_p"]
    service = lab._service_entity_id(
        dict(target_id="server", network_scope=domain, instance_id=dst), port
    )
    if "method" in x:
        code = x["status_code"]
        payload = dict(
            namespace=HTTP,
            method=x["method"],
            scheme="http",
            host=x["host"],
            path=x["uri"],
            status_code=code,
            request_bytes=x["request_body_len"],
            response_bytes=x["response_body_len"],
        )
        action, ok = "request", code < 400
    else:
        code = x["conn_state"]
        payload = dict(
            namespace=FLOW,
            source=dict(ip=src, port=x["id.orig_p"]),
            destination=dict(ip=dst, port=port),
            transport="tcp",
            application_protocol="http",
            direction="internal",
            bytes=x["orig_bytes"] + x["resp_bytes"],
            packets=x["orig_pkts"] + x["resp_pkts"],
            connection_state=code,
        )
        action, ok = "connect", code == "SF"
    e = lab._event(
        payload["namespace"],
        clean(x),
        ref,
        seq,
        x["offset"],
        payload,
        src,
        dst,
        action,
        "success" if ok else "failure",
        str(code),
        target_service_id=service,
    )
    e["temporal"]["ordering"]["domain"] = domain
    e["temporal"]["ingest_timestamp"] = end
    e["source"]["collector"] = "b2832_offline"
    return lab.validate_normalized_event(
        lab.with_digest(e, id_field="event_id", id_prefix="evt")
    )


def build(run, i, kind, slot, flows, http, refs, anchor):
    rows = sorted(flows + http, key=lambda x: (x["ts"], x["log"], x["offset"]))
    domain = "leaf-" + run + "-" + i
    end = lab._iso(max(x["ts"] + x.get("duration", 0) for x in rows))
    events = [event(x, j, refs[x["log"]], domain, end) for j, x in enumerate(rows)]
    window = dict(start=lab._iso(rows[0]["ts"]), end=end, ordering_domain=domain)
    obs = lab.with_digest(
        dict(
            schema_version="observation_bundle_v1",
            window=window,
            temporal_summary=dict(event_time=lab._iso(rows[-1]["ts"]), ingest_time=end),
            event_refs=[
                dict(event_id=e["event_id"], canonical_digest=e["canonical_digest"])
                for e in events
            ],
            entity_refs=[],
            aggregation=dict(
                method=kind,
                builder="b2832",
                builder_version="1",
                causal=False,
                event_count=len(events),
            ),
            telemetry_capability_refs=sorted({e["event_type"] for e in events}),
            raw_evidence_refs=[
                dict(evidence_id=refs[k]["evidence_id"], sha256=refs[k]["sha256"])
                for k in sorted({x["log"] for x in rows})
            ],
            feature_generation_refs=[],
            correlation_context=dict(
                correlation_keys=["source.ip"], parent_bundle_refs=[]
            ),
            ground_truth_included=False,
        ),
        id_field="bundle_id",
        id_prefix="obs",
    )
    b.validate_observation_bundle(obs, events=events)
    v, q = vector(events, end)
    require(list(v) == PLAN["features"], "feature order")
    graph = lab.build_interaction_graph([obs], [events])
    bundle = lab.build_feature_bundle(obs, events, interaction_graph=graph)
    native = b.native(bundle, [d.detector_id for d in b.DETECTORS])
    t = trace(dict(obs=obs, events=events, state="unknown", native=native, q=q))
    legacy = None
    if flows:
        with TemporaryDirectory() as tmp:
            for name, part in [("conn", flows), ("http", http)]:
                (Path(tmp) / (name + ".log")).write_text(
                    "".join(
                        json.dumps(clean(x)) + "\n"
                        for x in sorted(part, key=lambda x: x["offset"])
                    ),
                    encoding="utf8",
                )
            env, _ = lab.SessionFeatureAdapter().extract_window(
                Path(tmp), obs["bundle_id"], 0, window_duration_seconds=1.0  # frozen B projection
            )
        legacy = b.project(
            lab.build_feature_bundle(
                obs,
                events,
                legacy_values=list(env["features"].values()),
                interaction_graph=graph,
            )
        )
        require(sorted(legacy) == PLAN["legacy"], "C5 order")
    info = dict(
        id=f"{run}/{i}/{kind}/{slot}",
        run=run,
        sensor=i,
        kind=kind,
        slot=slot,
        bundle=obs["bundle_id"],
        window=window,
        offsets=[[x["log"], x["offset"]] for x in rows],
        groups=t["groups"],
        v=v,
        q=q,
        target=kind == "triple"
        and [x["uri"] for x in http] == ["/old", "/missing", "/docs"]
        and http[1]["status_code"] == 404,
        crosses=kind == "fixed" and rows[0]["ts"] < anchor + 30 * int(slot),
    )
    return dict(info=info, v=v, q=q, x=legacy, native=native, events=events, trace=t)


def observations(run, stats, logs, excluded):
    anchor = datetime.fromisoformat(stats["source"]["start"]).timestamp()
    refs = {
        k: lab._raw_ref(ROOT / "events" / ("vsource" + run) / k, run + "/" + k)
        for k in logs
        if k.startswith(("conn", "http"))
    }
    require(
        all(v["sha256"] == stats["source"]["hashes"][k] for k, v in refs.items()),
        "changed",
    )
    for i in "01":
        for args in windows(logs, i, anchor, excluded):
            yield build(run, i, *args, refs, anchor)
