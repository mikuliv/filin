"""behavior_b47_v1. Только события закрытого окна, без данных контроллера."""
from collections import Counter
import math
import statistics

from tools.vnext.evidence import parse_time
from tools.vnext.telemetry import assert_no_ground_truth_leakage, validate_normalized_event

BLOCKS = dict(
    relative=("per_flow", "resource_share", "error_share", "rate"),
    robust=("gap_median", "gap_mad_ratio", "byte_mad_ratio"),
    behavior=("adjacent_repeat", "concentration", "half_overlap"),
    context=("service_share", "flow_failure", "account_share"),
)
COMPACT = ("error_share", "gap_mad_ratio", "adjacent_repeat", "service_share", "flow_failure")
FIELDS = sum(BLOCKS.values(), ())


def ratio(num, den):
    if not math.isfinite(num) or not math.isfinite(den) or den < 0:
        raise ValueError("invalid ratio")
    return num/den if den else None


def relative_mad(values):
    if len(values) < 3:
        return None
    med = statistics.median(values)
    return ratio(statistics.median(abs(x-med) for x in values), med)


def features(events, end):
    assert_no_ground_truth_leakage(events)
    seen, unique = set(), []
    for e in events:
        validate_normalized_event(e)
        if parse_time(e["temporal"]["event_timestamp"]) > parse_time(end):
            raise ValueError("future event")
        key = e["provenance"]["source_record_id"]
        if key not in seen:
            seen.add(key)
            unique.append(e)
    unique.sort(key=lambda e: (parse_time(e["temporal"]["event_timestamp"]),
                               e["temporal"]["ordering"]["sequence"]))
    types = Counter(e["event_type"] for e in unique)
    flow = [e for e in unique if e["event_type"] == "network.flow"]
    http = [e for e in unique if e["event_type"] == "http.request"]
    accounts = [e["payload"]["account_entity_id"] for e in unique if e["event_type"] == "auth.attempt"]
    paths = [e["payload"]["path"] for e in http]
    counts = Counter(paths)
    services = [ref["entity_id"] for e in flow for ref in e["entity_refs"] if ref["role"] == "target"]
    times = [parse_time(e["temporal"]["event_timestamp"]) for e in http or flow]
    gaps = [(v-u).total_seconds()*1000 for u,v in zip(times,times[1:])]
    n, m = len(http), len(flow)
    first, last = set(paths[:n//2]), set(paths[n//2:])
    values = dict(
        per_flow=ratio(n, m) if n else None,
        resource_share=ratio(len(counts), n),
        error_share=ratio(sum(e["payload"]["status_code"] >= 400 for e in http), n),
        rate=ratio(1000*(n-1), sum(gaps)) if n >= 2 else None,
        gap_median=statistics.median(gaps) if gaps else None,
        gap_mad_ratio=relative_mad(gaps),
        byte_mad_ratio=relative_mad([e["payload"]["bytes"] for e in flow]),
        adjacent_repeat=ratio(sum(a == b for a,b in zip(paths,paths[1:])), max(0,n-1)),
        concentration=ratio(sum(c*c for c in counts.values()), n*n),
        half_overlap=ratio(len(first & last), len(first | last)) if n >= 4 else None,
        service_share=ratio(len(set(services)), m) if len(services) == m else None,
        flow_failure=ratio(sum(e["action"]["outcome"] == "failure" for e in flow), m),
        account_share=ratio(len(set(accounts)),len(accounts)))
    missing = sum(v is None for v in values.values())/len(values)
    quality = dict(sources=sorted(types), n=len(unique), missing=missing,
                   duplicates=ratio(len(events)-len(unique), len(events)),
                   ties=gaps.count(0), provenance="validated" if events else "unavailable",
                   history="unavailable", flag=bool(not m or not n or n < 3 or len(unique) != len(events)
                                                    or missing > .5 or 0 in gaps))
    if any(v is not None and not math.isfinite(v) for v in values.values()):
        raise ValueError("nonfinite")
    return values, quality
