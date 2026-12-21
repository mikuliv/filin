"""Воспроизводимая привязка журналов к фактическому обмену."""

import json, sys, time, hashlib
from lab.research.b1317.runner import DATA, joins, verify, LAB
from ml.experiments.campaign_b47 import lab, b
from ml.experiments.corpus_b812 import vector
from tools.vnext.context import build_context_fact, context_fact_state
from .audit import ROOT, save, read, sha, OUT

CACHE = ROOT / "observations"


def normalize(folder):
    receipt = verify(folder)
    if receipt["protocol"] != sha(OUT / "protocol.json") or receipt["client"] != sha(
        LAB / "traffic.py"
    ):
        raise ValueError("configuration")
    files = ["conn.log", "http.log", "traffic.pcap"]
    refs = [
        lab._raw_ref(
            folder / "raw" / f,
            f"{folder.name}/raw/{f}",
            "pcap" if f.endswith("pcap") else "log",
        )
        for f in files
    ]
    for j, (win, pairs) in enumerate(joins(folder)):
        events = []
        links = []
        for (ci, c), (hi, h), pi in pairs:
            src, dst = c["id.orig_h"], c["id.resp_h"]
            port = c["id.resp_p"]
            service = lab._service_entity_id(
                dict(
                    target_id="server",
                    network_scope="filin-b1317",
                    instance_id=receipt.get(
                        "instance", "pilot" if int(folder.name[3:]) < 2 else "main"
                    ),
                ),
                port,
            )
            state = c["conn_state"]
            payload = dict(
                namespace="network.flow",
                source=dict(ip=src, port=c["id.orig_p"]),
                destination=dict(ip=dst, port=port),
                transport="tcp",
                application_protocol="http",
                direction="internal",
                bytes=c["orig_bytes"] + c["resp_bytes"],
                packets=c["orig_pkts"] + c["resp_pkts"],
                connection_state=state,
            )
            events.append(
                lab._event(
                    "network.flow",
                    c,
                    refs[0],
                    len(events),
                    ci,
                    payload,
                    src,
                    dst,
                    "connect",
                    "success" if state == "SF" else "failure",
                    state,
                    target_service_id=service,
                )
            )
            code = h["status_code"]
            payload = dict(
                namespace="http.request",
                method=h["method"],
                scheme="http",
                host=h["host"],
                path=h["uri"],
                status_code=code,
                request_bytes=h["request_body_len"],
                response_bytes=h["response_body_len"],
            )
            events.append(
                lab._event(
                    "http.request",
                    h,
                    refs[1],
                    len(events),
                    hi,
                    payload,
                    src,
                    dst,
                    "request",
                    "success" if code < 400 else "failure",
                    str(code),
                    target_service_id=service,
                )
            )
            links.append(
                [pi, ci, hi, c["uid"], lab.canonical_digest(c), lab.canonical_digest(h)]
            )
        end = lab._iso(max(c["ts"] + c["duration"] for (_, c), _, _ in pairs))
        start = lab._iso(min(c["ts"] for (_, c), _, _ in pairs))
        for e in events:
            e["temporal"]["ordering"]["domain"] = "filin-b1317"
            e["temporal"]["ingest_timestamp"] = end
            e["source"]["collector"] = "b1317_offline"
        events = [
            lab.validate_normalized_event(
                lab.with_digest(e, id_field="event_id", id_prefix="evt")
            )
            for e in events
        ]
        obs = lab.with_digest(
            dict(
                schema_version="observation_bundle_v1",
                window=dict(start=start, end=end, ordering_domain="filin-b1317"),
                temporal_summary=dict(
                    event_time=lab.to_iso(
                        max(
                            lab.parse_time(e["temporal"]["event_timestamp"])
                            for e in events
                        )
                    ),
                    ingest_time=lab.to_iso(lab.parse_time(end)),
                ),
                event_refs=[
                    dict(event_id=e["event_id"], canonical_digest=e["canonical_digest"])
                    for e in events
                ],
                entity_refs=[],
                aggregation=dict(
                    method="docker_execution_window",
                    builder="b1317",
                    builder_version="1",
                    causal=True,
                    event_count=len(events),
                ),
                telemetry_capability_refs=["http.request", "network.flow"],
                raw_evidence_refs=[
                    dict(evidence_id=r["evidence_id"], sha256=r["sha256"]) for r in refs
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
        masked, _ = vector(events[::2], end)
        bundle = lab.build_feature_bundle(
            obs, events, interaction_graph=lab.build_interaction_graph([obs], [events])
        )
        native = b.native(bundle, [d.detector_id for d in b.DETECTORS])
        fact = build_context_fact(
            service,
            "service.protocol",
            "http",
            source="zeek",
            provenance={"sha256": refs[1]["sha256"], "run": folder.name},
            trust="OBSERVED",
            first_seen=end,
            last_seen=end,
            validity={"from": end, "until": end},
        )
        yield dict(
            group=folder.name,
            slot=j,
            client=win["client"],
            family=win["profile"],
            env=int(folder.name[3:]) % 6,
            links=links,
            obs=obs,
            events=events,
            v=v,
            q=q,
            masked=masked,
            native=native,
            context=fact,
            state=context_fact_state(fact, end, stale_after_seconds=1),
        )


def build(i, repeat=False):
    CACHE.mkdir(exist_ok=True)
    folder = DATA / f"run{i:03}"
    p = CACHE / (folder.name + ".json")
    if p.exists() and not repeat:
        return
    rows = list(normalize(folder))
    if p.exists():
        if rows != read(p):
            raise ValueError("replay")
    else:
        tmp = p.with_suffix(".tmp")
        save(tmp, rows)
        tmp.replace(p)


if __name__ == "__main__":
    for i in range(int(sys.argv[1]), int(sys.argv[2])):
        if not (DATA / f"run{i:03}" / "receipt.json").exists():
            break
        build(i, "--verify" in sys.argv)
        print(i, flush=True)
