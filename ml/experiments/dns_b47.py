"""Положительный контроль DNS вне обучающих и оценочных окон."""
import subprocess
import time
import uuid

from ml.experiments.campaign_b47 import ROOT, b, docker, lab, preflight, zeek
from tools.vnext.features import dns_features

# Only two fixed A questions in the internal namespace, no forwarding.
QUESTION = r"""
import socket, time
packet = bytes.fromhex("4701010000010000000000000566696c696e04746573740000010001")
"""
SERVER = QUESTION + r"""
with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
    s.settimeout(12)
    s.bind(("0.0.0.0", 53))
    for _ in range(2):
        data, peer = s.recvfrom(512)
        if data != packet:
            raise ValueError("unexpected question")
        s.sendto(packet[:2]+bytes.fromhex("81800001000100000000")+packet[12:]
                 +bytes.fromhex("c00c000100010000003c0004c0000201"),peer)
"""
CLIENT = QUESTION + r"""
with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
    s.settimeout(3)
    for _ in range(2):
        s.sendto(packet, ("target-http",53))
        if not s.recv(512).endswith(bytes.fromhex("c0000201")):
            raise ValueError("DNS reply")
        time.sleep(.15)
"""


def normalize(folder):
    log = folder/"zeek/dns.log"
    raw = lab._raw_ref(log, "dns/zeek/dns.log")
    cap = lab._raw_ref(folder/"capture/traffic.pcap", "dns/capture/traffic.pcap", "pcap")
    events = []
    for i, row in enumerate(lab.parse_zeek_log(log)):
        if row["query"] != "filin.test" or row["answers"] != ["192.0.2.1"]:
            raise ValueError("unexpected DNS")
        payload = dict(namespace="dns.query", question_name=row["query"],
                       question_type=row["qtype_name"], answers=row["answers"],
                       response_code=row["rcode_name"])
        events.append(lab._event("dns.query", row, raw, i, i, payload, row["id.orig_h"],
                                 row["id.resp_h"], "query", "success", row["rcode_name"]))
    if len(events) != 2:
        raise ValueError("DNS count")
    start, end = [e["temporal"]["event_timestamp"] for e in events]
    obs = lab.with_digest(dict(
        schema_version="observation_bundle_v1",
        window=dict(start=start, end=end, ordering_domain=lab.NETWORK),
        temporal_summary=dict(event_time=end, ingest_time=events[-1]["temporal"]["ingest_timestamp"]),
        event_refs=[dict(event_id=e["event_id"], canonical_digest=e["canonical_digest"]) for e in events],
        entity_refs=[], aggregation=dict(method="docker_execution_window", builder="b47_dns",
                                         builder_version="1.0.0", causal=True, event_count=len(events)),
        telemetry_capability_refs=["dns.query"],
        raw_evidence_refs=[dict(evidence_id=r["evidence_id"], sha256=r["sha256"]) for r in (cap, raw)],
        feature_generation_refs=[], correlation_context=dict(correlation_keys=["source.ip","destination.ip"],
                                                             parent_bundle_refs=[]), ground_truth_included=False),
        id_field="bundle_id", id_prefix="obs")
    b.validate_observation_bundle(obs, events=events)
    group = dns_features(obs, events)
    bundle = lab.build_feature_bundle(obs, events)
    b.validate_feature_bundle(bundle)
    b.save(folder/"events.json", events)
    b.save(folder/"observation.json", obs)
    b.save(folder/"features.json", bundle)
    return dict(pcap=cap["sha256"], log=raw["sha256"], status=group["status"], values=group["values"],
                missing=dns_features(obs, [])["status"])


def main():
    preflight()
    old = lab.ARTIFACT_ROOT
    root = ROOT/("control-"+uuid.uuid4().hex)
    folder = root/"dns"
    for part in ("capture", "zeek"):
        (folder/part).mkdir(parents=True)
    lab.ARTIFACT_ROOT = root
    try:
        lab.compose("up", "--pull", "never", "--no-build", "-d")
        if docker("network", "inspect", lab.NETWORK, "--format", "{{.Internal}}") != "true":
            raise RuntimeError("external connectivity")
        sensor = lab.CONTAINERS["sensor"]
        docker("exec", "-d", lab.CONTAINERS["target-http"], "python", "-c", SERVER)
        with subprocess.Popen(["docker","exec",sensor,"tcpdump","-i","eth0","--immediate-mode",
                               "-U","-s","0","-w","/artifacts/dns/capture/traffic.pcap","udp","port","53"],
                              stderr=subprocess.PIPE, text=True) as proc:
            try:
                if "listening on eth0" not in proc.stderr.readline():
                    raise RuntimeError("no sensor")
                docker("exec", lab.CONTAINERS["generator"], "python", "-c", CLIENT)
                time.sleep(.45)
            finally:
                docker("exec", sensor, "pkill", "-2", "tcpdump")
                _, stats = proc.communicate(timeout=10)
            if proc.returncode or "0 packets dropped by kernel" not in stats.splitlines():
                raise RuntimeError(stats)
        zeek(folder)
        result = normalize(folder)
        b.save(ROOT/"dns.json", result)
        print(result)
    finally:
        lab.compose("down", "--timeout", "1")
        lab.ARTIFACT_ROOT = old


if __name__ == "__main__":
    main()
