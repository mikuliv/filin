"""Sparse partial order and evidence dependencies. No causal inference."""
from collections import defaultdict
from graphlib import TopologicalSorter
from itertools import pairwise

from tools.vnext.evidence import interval_relation
from .adapters import inspect_imports
from .identity import Row, applicable, check, extent, index, resolve, normalize


def dependencies(doc: Row) -> dict[str, list[str]]:
    parents = {e["id"]: [] for e in doc["events"]}
    for row in doc["facts"] + doc["assertions"]:
        parents[row["id"]] = [row["event"]]
    # Invalidated facts and identity claims remain visible but may not support new inferences.
    events = index(doc["events"])
    actions = {d["assertion"]: d["action"] for d in doc["decisions"]}
    invalid = {r["id"] for r in doc["facts"] + doc["assertions"]
               if r.get("revoked") or not applicable(r, events[r["event"]])
               or actions.get(r["id"]) in ("revoke", "reject", "split")}
    for node in doc["evidence"]:
        parents[node["id"]] = sorted(set(node["parents"]))
    for d in doc["detections"]:
        refs = {d["observation_ref"], *d.get("supporting_evidence", []),
                *d.get("contradictory_evidence", [])}
        if "feature_bundle_ref" in d:
            refs.add(d["feature_bundle_ref"])
        parents[d["id"]] = sorted(refs)
    check(sum(map(len, parents.values())) <= 100000, "dependency budget")
    owners = {}
    for key in TopologicalSorter(parents).static_order():
        check(key in parents, "missing dependency")
        check(invalid.isdisjoint(parents[key]), "withdrawn or expired dependency")
        roots = {owners[p] for p in parents[key]}
        check(len(roots) <= 1, "mixed observation ownership")
        owners[key] = next(iter(roots), key)
    for n in doc["evidence"]:
        check(n["source"] == events[owners[n["id"]]]["source"], "source mismatch")
    nodes = index(doc["evidence"])
    for d in doc["detections"]:
        if "feature_bundle_ref" in d:
            check(nodes.get(d["feature_bundle_ref"], {}).get("kind") == "feature", "wrong feature type")
    return parents


def relation(left: Row, right: Row) -> str:
    if (left.get("clock") and left["clock"] == right.get("clock")
            and all("time" in e and "epsilon" in e for e in (left, right))):
        return interval_relation(extent(left), extent(right), left["epsilon"] + right["epsilon"])
    return "UNKNOWN"


def relations(doc: Row) -> tuple[list, list]:
    events = index(doc["events"])
    sessions, streams = defaultdict(list), defaultdict(list)
    order = {k: set() for k in events}
    edges, pairs = [], set()

    def add(a: str, b: str, kind: str, basis: str) -> None:
        check(a != b and a in events and b in events, "invalid relation endpoints")
        if kind == "PRECEDES":
            order[b].add(a)
        edges.append(dict(left=a, right=b, type=kind, basis=basis,
                          status="OBSERVED" if kind in ("SAME_SESSION", "PRECEDES") else "HYPOTHESIS"
                          if kind in ("POSSIBLY_RELATED", "COMMUNICATED_WITH") else "UNCERTAIN"))

    for key, e in events.items():
        if "session" in e:
            sessions[e["source"], e["session"]].append(key)
        else:
            sessions[None, key].append(key)
        if "stream" in e:
            streams[e["source"], e["stream"]].append(key)
    sequences = sorted(sessions.values())
    for group in sequences:
        timed = sorted((extent(events[k])[0], k) for k in group if "time" in events[k])
        for a, b in pairwise(group):
            add(a, b, "SAME_SESSION", events[a]["session"])
            pairs.add((a, b))
        pairs.update((a[1], b[1]) for a, b in pairwise(timed))
    for group in streams.values():
        for a, b in pairwise(sorted(group, key=lambda k: events[k]["sequence"])):
            check(events[a]["sequence"] != events[b]["sequence"], "duplicate local sequence")
            add(a, b, "PRECEDES", "local:" + events[a]["stream"])
            pairs.add((a, b))
    for link in doc["links"]:
        a, b = link["left"], link["right"]
        check(a in events and b in events and link["basis"] in (a, b), "foreign relation")
        if link["type"] == "PRECEDES":
            check(relation(events[a], events[b]) == "PRECEDES", "unsupported strict order")
        else:
            add(a, b, link["type"], link["basis"])
        pairs.add((a, b))
    for a, b in sorted({tuple(sorted(p)) for p in pairs}):
        kind = relation(events[a], events[b])
        if kind == "PRECEDES_REVERSED":
            a, b, kind = b, a, "PRECEDES"
        add(a, b, kind, "event_time_extent" if kind != "UNKNOWN" else "no_clock_bound")
    tuple(TopologicalSorter(order).static_order())
    return edges, sequences


def hypotheses(group: list[str], by_event: dict) -> list:
    routine, unusual, gaps = [], [], []
    for key in group:
        for item in by_event[key]:
            if item.get("abstention_reason") or item.get("distribution_status") == "OUT_OF_SCOPE":
                gaps.append(item["id"])
            elif item.get("signal") == "routine" or item.get("kind") in ("monitoring", "maintenance"):
                routine.append(item["id"])
            elif item.get("signal") == "unusual" or item.get("kind") in ("anomalous", "revoked_access"):
                unusual.append(item["id"])
    config = [r["id"] for k in group for r in by_event[k] if r.get("kind") == "misconfiguration"]
    return [dict(id=group[0] + ":" + code, description=text, support=yes, contradictions=no,
                 missing=need, abstentions=gaps, status="OPEN", limitation="Требуется ручная проверка")
            for code, text, yes, no, need in (
                ("routine", "Штатная операция или мониторинг", routine, unusual, "План работ"),
                ("unusual", "Необычная активность", unusual, routine, "Журнал операций"),
                ("configuration", "Ошибка конфигурации", config, [], "История изменений"),
                ("unknown", "Недостаточно данных для объяснения", gaps, [], "Покрытие источников"))]


def analyze(doc: Row) -> Row:
    imports, attack = inspect_imports(doc)
    graph = dependencies(doc)
    edges, groups = relations(doc)
    events = index(doc["events"])
    by_event = defaultdict(list)
    for fact in doc["facts"]:
        if (not fact.get("revoked") and fact["trust"] == "authoritative"
                and applicable(fact, events[fact["event"]])):
            by_event[fact["event"]].append(fact)
    for d in doc["detections"]:
        by_event[d["observation_ref"]].append(d)
    sequences = [dict(events=g, hypotheses=hypotheses(g, by_event)) for g in groups]
    return dict(resolutions=resolve(doc), relations=edges, sequences=sequences, dependencies=graph,
                roots=sorted(events), verification="MISSING_SOURCE" if doc["missing"] or
                any("raw_digest" not in e for e in events.values()) else "UNVERIFIED",
                attack=attack, imports=imports)


def validate_input(data: Row) -> Row:
    doc = normalize(data)
    analyze(doc)
    return doc


def reconstruct(data: Row) -> Row:
    return analyze(normalize(data))
