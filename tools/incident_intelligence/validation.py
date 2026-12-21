"""Воспроизводимые эксперименты с контролируемой потерей наблюдений."""

from collections import Counter, defaultdict
from random import Random
from .campaign import metrics
from .demo import stamp, entity, assertion, demonstrate
from .identity import digest, encode, check, resolve_entities
from .reconstruction import reconstruct
from .evidence import scoped_identity, link_sessions, assess_claim, temporal


def pairs(labels, truth):
    # Таблица сопряжённости вместо материализации всех пар.
    def count(keys):
        return sum(n * (n - 1) // 2 for n in Counter(keys).values())

    left = [label or ("singleton", k) for k, label in labels.items()]
    right = [truth[k] for k in labels]
    tp = count(zip(left, right))
    fp = count(left) - tp
    fn = count(right) - tp
    n = len(left)
    return metrics(dict(tp=tp, fp=fp, fn=fn, tn=n * (n - 1) // 2 - tp - fp - fn))


def population(kind, size, addresses, period, sources):
    doc = dict(
        schema_version="case_v1",
        case_id="population",
        as_of=stamp(40),
        entities=[],
        events=[],
        assertions=[],
    )
    truth = {}
    registry = {}
    names = {}
    for i in range(size * 5):
        owner = i % size
        tick = i // size
        key = f"e{i}"
        name = f"n{i}"
        truth[key] = owner
        observed = entity(name, kind, f"alias{(owner+tick)%addresses}")
        observed["namespace"] = f"zone{owner%2}"
        e = dict(
            id=key,
            source="sensor",
            type="seen",
            entities=[name],
            clock="local",
            time=stamp(2 + tick),
            epsilon=0.1,
        )
        doc["entities"].append(observed)
        doc["events"].append(e)
        if period and i % period == 0:
            continue

        def add(target, source, active, until=20, basis="inventory"):
            a = assertion(
                "a" + str(len(doc["assertions"])), key, f"target{target}", basis
            )
            a.update(entity=name, source=source, valid_to=stamp(until))
            doc["assertions"].append(a)
            if active:
                registry[digest([doc["case_id"], observed, e, a])] = active

        names[key] = f"target{owner}"
        if period and i % (period + 1) == 0:
            add((owner + 2) % size, "registry", None)
        elif period and i % (period + 2) == 0:
            add((owner + 2) % size, "registry", "revoked")
        elif period and i % (period + 3) == 0:
            add(owner, "registry", "active", 2 + tick)
        elif period and i % (period + 4) == 0:
            add(owner, "registry", "active", basis="alias")
            add((owner + 2) % size, "directory", "active", basis="alias")
        else:
            for j in range(sources):
                add(owner, f"registry{j}", "active")
            if period and i % (period + 5) == 0:
                add((owner + 2) % size, "directory", "active")
    # Подтверждения выдаёт отдельный реестр. Входное решение без квитанции недостаточно.
    doc["decisions"] = []
    for i, a in enumerate(doc["assertions"]):
        if i % 7 == 0 and a["basis"] == "inventory":
            decision = dict(
                action="confirm",
                assertion=a["id"],
                reason="Сверка",
                actor="review",
                time=stamp(15),
            )
            doc["decisions"].append(decision)
            registry[digest([doc["case_id"], a, decision])] = "active"
    return doc, registry, truth, names


def identity_study():
    out = []
    for kind in (
        "Host",
        "Account",
        "Device",
        "Principal",
        "ServiceInstance",
        "NetworkInterface",
        "Process",
        "Application",
    ):
        for params in [(8, 8, 0, 1), (16, 8, 11, 2), (24, 4, 5, 1), (32, 3, 3, 2)]:
            doc, registry, truth, names = population(kind, *params)
            proposed, excluded = scoped_identity(doc, registry)
            row = dict(
                kind=kind, parameters=params, excluded=Counter(excluded.values())
            )
            entities = {x["id"]: x for x in doc["entities"]}
            for method, results in (
                ("current", resolve_entities(doc)),
                ("scoped", proposed),
            ):
                labels = {}
                states = Counter()
                for r in results:
                    e = entities[r["entity"]]
                    key = r["event"]
                    status = r["status"]
                    states[status] += 1
                    label = None
                    if status in ("STRONG", "EXACT"):
                        label = r["candidates"][0]
                        expected = "ce:" + digest(
                            [kind, e["namespace"], e["scope"], names[key]]
                        )
                        states["wrong_" + status] += label != expected
                    labels[key] = label
                n = len(labels)
                row[method] = dict(
                    pairs(labels, truth),
                    n=n,
                    states=states,
                    coverage=(states["EXACT"] + states["STRONG"]) / n,
                    unresolved=states["UNRESOLVED"] / n,
                    ambiguous=states["AMBIGUOUS"] / n,
                )
            out.append(row)
    return out


def sensitivity(kind):
    """Меняется один фактор на фиксированной выборке наблюдений."""
    results = {}
    for factor in ("omitted", "revoked", "expired", "conflict", "alias", "source_loss"):
        levels = {}
        for pct in (0, 10, 25, 50):
            doc, registry, truth, _ = population(
                kind, 20, 5, 0, 2 if factor == "source_loss" else 1
            )
            selected = set(Random(121).sample(range(100), pct))
            retained = []
            for a in doc["assertions"]:
                i = int(a["event"][1:])
                if i not in selected:
                    retained.append(a)
                    continue
                if factor == "omitted" or (
                    factor == "source_loss" and a["source"] == "registry0"
                ):
                    continue
                retained.append(a)
                event = doc["events"][i]
                if factor == "conflict":
                    a = dict(
                        a, id="counter" + str(i), target="competing", source="second"
                    )
                    retained.append(a)
                elif factor == "alias":
                    a["basis"] = "alias"
                elif factor == "expired":
                    a["valid_to"] = event["time"]
                key = digest([doc["case_id"], doc["entities"][i], event, a])
                registry[key] = "revoked" if factor == "revoked" else "active"
            ids = {a["id"] for a in retained}
            doc["assertions"] = retained
            doc["decisions"] = [d for d in doc["decisions"] if d["assertion"] in ids]
            rows, _ = scoped_identity(doc, registry)
            labels = {
                v["event"]: (
                    v["candidates"][0] if v["status"] in ("EXACT", "STRONG") else None
                )
                for v in rows
            }
            counts = pairs(labels, truth)["counts"]
            levels[str(pct)] = [
                sum(bool(x) for x in labels.values()),
                counts["tp"],
                counts["fp"],
            ]
        results[factor] = levels
    return results


def observations(mode):
    rng = Random(513)
    truth = {}
    events = []
    tokens = rng.sample(range(100, 999), 16)
    visible = set(rng.sample(range(160), [160, 120, 80, 40, 0, 160, 40, 0][mode]))
    for i in range(160):
        task, step = divmod(i, 10)
        key = f"e{(i*37)%163}"
        truth[key] = task
        # Два последовательных задания могут использовать один канал.
        scope = f"app{task%2}"
        conn = f"c{task//4}"
        depth = 10 * ((task // 2) % 2) + step + 1
        e = dict(
            id=key,
            connection=conn,
            scope=scope,
            account=f"user{task%4}",
            depth=depth,
            minute=step,
            ip=f"ip{step//5}",
            ingestion=160 - i,
        )
        if step in (0, 9) and task % 5 != 0:
            e["boundary"] = "login" if step == 0 else "logout"
        if i in visible:
            e["session"] = f"s{tokens[task]}" if mode != 5 else f"s{task%3}"
        if mode == 6 and i % 3 == 0:
            e.pop("account")
            e.pop("scope")
        if mode == 7:
            e["connection"] = "shared"
            e["scope"] = "portal"
        events.append(e)
    rng.shuffle(events)
    return events, truth


def c2(events):
    identifiers = {e["session"] for e in events if "session" in e}
    doc = dict(
        schema_version="case_v1",
        case_id="comparison",
        as_of=stamp(30),
        entities=[entity(k, "Session", k) for k in identifiers]
        + [entity("ip", "IPAddress", "shared")],
        events=[],
    )
    for e in events:
        row = dict(id=e["id"], source="sensor", type="request", entities=["ip"])
        if "session" in e:
            row["entities"].append(e["session"])
            row["session"] = e["session"]
        doc["events"].append(row)
    return {
        k: i + 1
        for i, g in enumerate(reconstruct(doc)["sequences"])
        for k in g["events"]
    }


def reconstruction_study():
    out = {}
    for mode in range(8):
        events, truth = observations(mode)
        origin = digest([events, truth])
        runs = {}
        for loss in (0, 5, 10, 25, 50, "start", "end", "middle"):
            if isinstance(loss, int):
                sample = events[len(events) * loss // 100 :]
            else:
                removed = {"start": {0, 1}, "end": {8, 9}, "middle": {4, 5}}[loss]
                sample = [e for e in events if e["minute"] not in removed]
            grants = {digest(e) for e in sample if e.get("session")}
            links = link_sessions(sample, grants)
            check(
                links == link_sessions(sample[::-1] + sample[:1], grants),
                "order or duplicate",
            )
            result = dict(
                origin=origin,
                missing=len(events) - len(sample),
                states=Counter(x["status"] for x in links.values()),
            )
            # Случаи с отсутствующими опорами определены планом опыта, вне алгоритма.
            unsupported = {
                e["id"]
                for e in sample
                if mode == 7 or (truth[e["id"]] % 5 == 0 and not e.get("session"))
            }
            result["without_anchors"] = len(unsupported)
            result["correct_unknown"] = sum(
                links[k]["status"] == "UNKNOWN" for k in unsupported
            )
            methods = dict(
                identifier={e["id"]: e.get("session") for e in sample},
                connection={e["id"]: e["connection"] for e in sample},
                time={e["id"]: e["minute"] // 3 + 1 for e in sample},
                c2=c2(sample),
                proposed={k: v["group"] for k, v in links.items()},
            )
            for name, labels in methods.items():
                groups = defaultdict(Counter)
                for k, v in labels.items():
                    groups[v or ("single", k)][truth[k]] += 1
                fragments = Counter()
                mixed = set()
                best = Counter()
                for g in groups.values():
                    fragments.update(g.keys())
                    for task, count in g.items():
                        best[task] = max(best[task], count)
                    if len(g) > 1:
                        mixed.update(g)
                result[name] = dict(
                    pairs(labels, truth),
                    surviving=len(labels),
                    unresolved=sum(v is None for v in labels.values()),
                    tasks=len(fragments),
                    fragmentation=sum(n > 1 for n in fragments.values())
                    / len(fragments),
                    completeness=sum(best.values()) / len(events),
                    mixed_rate=len(mixed) / len(fragments),
                    fragmented=sum(n > 1 for n in fragments.values()),
                    merged=len(mixed),
                    recovered=sum(best.values()),
                    total=len(events),
                )
            runs[str(loss)] = result
        out[f"S{mode}"] = runs
    return out


def clock_study():
    left = dict(id="a", clock="sensor", time=stamp(1), epsilon=0, ingestion=stamp(9))
    right = dict(id="b", clock="sensor", time=stamp(3), epsilon=0, ingestion=stamp(4))
    cases = [
        (left, right, "event", 1, "PRECEDES"),
        (left, dict(right, clock="other"), "event", 1, "UNKNOWN"),
        (
            left,
            {k: v for k, v in right.items() if k != "epsilon"},
            "event",
            1,
            "UNKNOWN",
        ),
        (left, right, "capture", 1, "UNKNOWN"),
        (left, right, "event", 2, "UNKNOWN"),
        (
            dict(left, end=stamp(4)),
            dict(right, end=stamp(5)),
            "event",
            1,
            "OVERLAP_UNKNOWN",
        ),
        (left, dict(right, time=stamp(1)), "event", 1, "SIMULTANEOUS"),
        (dict(left, sequence=8), dict(right, sequence=0), "sequence", 2, "UNKNOWN"),
    ]
    counts = Counter()
    for a, b, scope, epoch, expected in cases:
        observed = temporal(a, b, {digest(a): (scope, 1), digest(b): (scope, epoch)})
        counts[observed] += 1
        counts["false_precedes"] += observed == "PRECEDES" and expected != "PRECEDES"
        counts["incorrect"] += observed != expected
    return counts


def claims():
    rows = []
    for i in range(1, 21):
        card, _ = demonstrate(i)
        doc = card["inputs"][-1]
        objects = {x["id"]: x for x in doc["facts"] + doc["detections"]}
        for seq in card["reconstruction"]["sequences"]:
            for h in seq["hypotheses"]:
                for ref in h["support"]:
                    evidence = objects[ref]
                    key = evidence.get("event", evidence.get("observation_ref"))
                    event = next(e for e in doc["events"] if e["id"] == key)
                    check(key in seq["events"], "claim scope")
                    rows.append(
                        dict(
                            case=doc["case_id"],
                            kind="hypothesis",
                            subject=event["entities"],
                            action=event["type"],
                            object=h["description"],
                            time=event.get("time"),
                            source=evidence.get("source", evidence.get("detector_id")),
                            support=ref,
                            against=h["contradictions"],
                            rule=h["id"],
                            limitation=h["limitation"],
                            status=assess_claim("hypothesis", True, None, [ref]),
                        )
                    )
    return rows


if __name__ == "__main__":
    print(
        encode(
            dict(
                time=clock_study(),
                identity=identity_study(),
                sweep={k: sensitivity(k) for k in ("Host", "Account")},
                sessions=reconstruction_study(),
                claims=claims(),
            )
        )
    )
