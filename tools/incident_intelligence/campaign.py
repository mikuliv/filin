"""Контролируемые проверки C5. Эталон хранится вне входа алгоритма."""

from collections import Counter
from itertools import combinations
from random import Random
from .demo import stamp, assertion, entity, demonstrate
from .identity import digest, encode, resolve_entities, check
from .reconstruction import reconstruct
from .cards import validate_incident

# Тип, наблюдаемые значения, эталонная принадлежность, цели инвентаризации, ожидаемая неопределённость.
CASES = [
    ("Device", "ip1 ip2 ip1", "a a b", "x x y", "---"),
    ("Principal", "pc1 pc2 pc1", "a a b", "x x y", "---"),
    ("ServiceInstance", "port1 port2 port1", "a a b", "x x y", "---"),
    ("Account", "alex alex alex", "a b a", "x x x", "-N-"),
    ("Host", "alias alias host", "a a a", "xy xy x", "AC-"),
    ("Device", "old old new", "a b b", "x x y", "-R-"),
    ("Account", "login login login", "a a a", "x x x", "E-F"),
    ("Host", "name name name", "a b b", "x x y", "-S-"),
    ("Host", "ip ip ip", "a a a", "x x x", "U--"),
]


def ratio(n, d):
    return n / d if d else None


def metrics(c):
    tp, fp, fn, tn = (c[k] for k in ("tp", "fp", "fn", "tn"))
    return dict(
        counts=dict(c),
        precision=ratio(tp, tp + fp),
        recall=ratio(tp, tp + fn),
        f1=ratio(2 * tp, 2 * tp + fp + fn),
        false_merge=ratio(fp, fp + tn),
        false_split=ratio(fn, fn + tp),
    )


def identities():
    totals = {}
    for kind, values, truth, targets, flags in CASES:
        c = totals.setdefault(kind, Counter())
        doc = dict(
            schema_version="case_v1",
            case_id="check",
            as_of=stamp(10),
            events=[],
            entities=[],
            assertions=[],
            decisions=[],
        )
        for j, (value, ids, flag) in enumerate(
            zip(values.split(), targets.split(), flags, strict=True)
        ):
            ref, key = f"n{j}", f"e{j}"
            node = entity(ref, kind, value)
            if flag == "N":
                node["namespace"] = "second"
            doc["entities"].append(node)
            doc["events"].append(
                dict(
                    id=key,
                    source="sensor",
                    type="seen",
                    entities=[ref],
                    clock="local",
                    time=stamp(j + 1),
                    epsilon=0,
                )
            )
            for target in ids:
                if flag == "U":
                    continue
                a = assertion(
                    key + target, key, target, "alias" if flag == "A" else "inventory"
                )
                a["entity"] = ref
                if flag == "E":
                    a["valid_to"] = stamp(1)
                doc["assertions"].append(a)
                if flag in "RSF":
                    doc["decisions"].append(
                        dict(
                            action=dict(R="revoke", S="split", F="confirm")[flag],
                            assertion=a["id"],
                            reason="Сверка",
                            actor="review",
                            time=stamp(6),
                        )
                    )
        result = resolve_entities(doc)
        labels = []
        for r, flag in zip(result, flags, strict=True):
            status = r["status"]
            c["n"] += 1
            c[status] += 1
            confirmed = status in ("STRONG", "EXACT")
            labels.append(r["candidates"][0] if confirmed else None)
            expected = dict(A="AMBIGUOUS", C="CONFLICTING", F="EXACT", N="STRONG").get(
                flag, "STRONG" if flag == "-" else "UNRESOLVED"
            )
            c["incorrect"] += status != expected
            c["correct_unknown"] += status == expected and not confirmed
            c["missed"] += not confirmed and expected in ("STRONG", "EXACT")
            if confirmed:
                c["wrong_" + status] += status != expected
        for i, j in combinations(range(len(labels)), 2):
            same = truth.split()[i] == truth.split()[j]
            joined = labels[i] is not None and labels[i] == labels[j]
            c[
                "tp" if same and joined else "fn" if same else "fp" if joined else "tn"
            ] += 1
    return {
        k: dict(
            metrics(c),
            coverage=(c["STRONG"] + c["EXACT"]) / c["n"],
            unresolved=c["UNRESOLVED"] / c["n"],
            ambiguous=c["AMBIGUOUS"] / c["n"],
        )
        for k, c in totals.items()
    }


def sequences():
    # Эталон задаёт четыре параллельных сеанса. Входные ключи имеют другое пространство имён.
    truth = {f"e{i:02}": i % 4 for i in range(80)}
    shared = ["ip", "dns", "gw", "connection"]
    doc = dict(
        schema_version="case_v1",
        case_id="parallel",
        as_of=stamp(55),
        entities=[entity(k, "Host", k) for k in shared]
        + [entity(k, "Principal", k) for k in ("u", "v")]
        + [entity(k, "Session", k) for k in "abcd"],
        events=[],
    )
    for i, key in enumerate(truth):
        session = "bdac"[i % 4]
        doc["events"].append(
            dict(
                id=key,
                source="sensor",
                type="request",
                entities=shared + ["u" if session in "ab" else "v", session],
                session=session,
                time=stamp(i // 8),
                ingestion=stamp(50 - i // 4),
                clock="other" if i % 7 == 0 else "local",
                epsilon=0,
            )
        )
    origin = digest([truth, doc])
    order = list(truth)
    Random(45).shuffle(order)
    out = {}
    for loss in (0, 5, 10, 25, 50):
        removed = set(order[: len(order) * loss // 100])
        events = [e for e in doc["events"] if e["id"] not in removed]
        g = reconstruct(dict(doc, events=events))
        check(g == reconstruct(dict(doc, events=events[::-1])), "permutation")
        labels = {k: i for i, s in enumerate(g["sequences"]) for k in s["events"]}
        c = Counter()
        for a, b in combinations(labels, 2):
            same, joined = truth[a] == truth[b], labels[a] == labels[b]
            c[
                "tp" if same and joined else "fn" if same else "fp" if joined else "tn"
            ] += 1
        for edge in g["relations"]:
            kind = edge["type"]
            c[kind] += 1
            if kind == "PRECEDES":
                a, b = (int(edge[k][1:]) for k in ("left", "right"))
                c["invalid"] += (a % 7 == 0) != (b % 7 == 0) or a // 8 >= b // 8
        parts = [len({labels[k] for k in labels if truth[k] == i}) for i in range(4)]
        out[loss] = dict(
            metrics(c),
            origin=origin,
            removed=sorted(removed),
            fragmentation=sum(n > 1 for n in parts) / 4,
            completeness=len(labels) / len(truth),
            bad_precedes=ratio(c["invalid"], c["PRECEDES"]),
            unsupported_temporal=ratio(
                c["invalid"], len(g["relations"]) - c["SAME_SESSION"]
            ),
        )
    return out


def claim(ref, against, graph, verified):
    if ref not in graph["dependencies"]:
        return "unsupported"
    if against:
        return "contradicted"
    if ref in verified:
        return "supported"
    return "partially_supported" if graph["dependencies"][ref] else "unverifiable"


def cards():
    counts = Counter()
    for i in range(1, 21):
        card, _ = demonstrate(i)
        validate_incident(card)
        g = card["reconstruction"]
        counts["cards"] += 1
        counts["uncertainty"] += card["confidence_type"] == "NOT_ASSESSED" and bool(
            card["limitations"]
        )
        counts["attack"] += len(g["attack"])
        for s in g["sequences"]:
            for h in s["hypotheses"]:
                for ref in h["support"]:
                    counts["claims"] += 1
                    counts[claim(ref, h["contradictions"], g, set())] += 1
                    counts["broken"] += ref not in g["dependencies"]
    return dict(counts)


if __name__ == "__main__":
    print(encode(dict(identity=identities(), sequences=sequences(), cards=cards())))
