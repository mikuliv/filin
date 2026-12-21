"""Ограниченные выводы по наблюдаемым данным. Политика задаётся проверяющим."""

from collections import defaultdict
from datetime import datetime, timedelta
from hashlib import sha256
from .identity import check, digest, normalize, resolve, applicable, extent, index
from .reconstruction import relation


def bound_source(data, expected, *, accessible=True):
    if not accessible:
        return "UNAVAILABLE"
    if data is None:
        return "MISSING_SOURCE"
    if expected is None:
        return "UNRESOLVED"
    return "VERIFIED" if sha256(data).hexdigest() == expected else "DIGEST_MISMATCH"


def assess_claim(
    kind, expected, observed, refs, *, coverage=False, revoked=False, conflict=False
):
    """observed — результат повторного вычисления, а не значение из карточки."""
    if revoked:
        return "stale"
    if not refs:
        return "unsupported"
    if observed is None or kind not in ("count", "absence", "fact", "order", "session"):
        return "unverifiable"
    if kind == "absence" and not coverage and not observed:
        return "unverifiable"
    if conflict:
        return "contradicted"
    if observed != expected:
        if kind == "count" and observed < expected and not coverage:
            return "partially_supported"
        return "contradicted"
    if kind == "count" and not coverage:
        return "partially_supported"
    return "supported"


def scoped_identity(data, registry):
    """Реестр вне дела. Ключ — хеш выданного соответствия вместе с областью."""
    doc = normalize(data)
    events = index(doc["events"])
    entities = index(doc["entities"])
    excluded = {}
    approved = []
    for a in doc["assertions"]:
        e = events[a["event"]]
        key = digest([doc["case_id"], entities[a["entity"]], e, a])
        status = registry.get(key)
        if status != "active":
            excluded[a["id"]] = "REVOKED" if status == "revoked" else "UNVERIFIABLE"
        elif not applicable(a, e) or "epsilon" not in e:
            excluded[a["id"]] = "NOT_APPLICABLE"
        else:
            start, end = extent(e)
            margin = timedelta(seconds=e["epsilon"])
            if (
                start - datetime.fromisoformat(a["valid_from"]) < margin
                or datetime.fromisoformat(a["valid_to"]) - end <= margin
            ):
                excluded[a["id"]] = "NOT_APPLICABLE"
            else:
                approved.append(a)
    doc["assertions"] = approved
    accepted = index(approved)
    # Подтверждение из самого входа не должно повышать статус до EXACT.
    doc["decisions"] = [
        d
        for d in doc["decisions"]
        if d["assertion"] in accepted
        and (
            d["action"] != "confirm"
            or registry.get(digest([doc["case_id"], accepted[d["assertion"]], d]))
            == "active"
        )
    ]
    return resolve(doc), excluded


def temporal(left, right, guarantees):
    """Свидетельство относится к конкретным событиям и одной эпохе часов."""
    a, b = (guarantees.get(digest(e)) for e in (left, right))
    if (
        not isinstance(a, tuple)
        or len(a) != 2
        or a != b
        or a[0] != "event"
        or a[1] is None
        or not left.get("clock")
        or left["clock"] != right.get("clock")
    ):
        return "UNKNOWN"
    return relation(left, right)


def link_sessions(events, grants=frozenset()):
    """Подтверждённая привязка требует области и допустимого ключа сессии.
    Связь по соединению остаётся гипотезой и не служит новой опорой.
    """
    accepted = set()
    accounts = defaultdict(set)
    seen = {}
    for e in events:
        key = e["id"]
        check(key not in seen or seen[key] == e, "conflicting duplicate")
        seen[key] = e
        if (
            e.get("session")
            and e.get("scope")
            and e.get("account")
            and digest(e) in grants
        ):
            accepted.add(key)
            token = (e["scope"], e["session"])
            accounts[token].add(e["account"])

    output = {}
    for key, e in sorted(seen.items()):
        state = "UNKNOWN"
        group = None
        if key in accepted:
            token = (e["scope"], e["session"])
            if len(accounts[token]) > 1:
                state = "CONFLICTING"
            else:
                group = digest(token)
                state = "CONFIRMED"
        output[key] = dict(group=group, status=state)
    # trans_depth задаёт номер транзакции внутри одного соединения, не часы пользователя.
    streams = defaultdict(list)
    for e in seen.values():
        if e.get("connection") and e.get("scope") and type(e.get("depth")) is int:
            streams[e["scope"], e["connection"]].append(e)
    for stream in streams.values():
        if len({x["depth"] for x in stream}) != len(stream):
            continue
        segment = []
        for e in sorted(stream, key=lambda x: x["depth"]):
            # В разрыве могли остаться выход и вход другого пользователя.
            if segment and e["depth"] != segment[-1]["depth"] + 1:
                segment = []
            if e.get("boundary") == "login":
                segment = [e]
            elif segment:
                segment.append(e)
            if segment and e.get("boundary") == "logout":
                keys = [x["id"] for x in segment]
                groups = {output[k]["group"] for k in keys if output[k]["group"]}
                users = {x["account"] for x in segment if x.get("account")}
                if (
                    len(users) <= 1
                    and len(groups) <= 1
                    and all(output[k]["status"] != "CONFLICTING" for k in keys)
                ):
                    group = next(iter(groups), digest([keys[0], keys[-1]]))
                    for k in keys:
                        if output[k]["status"] == "UNKNOWN":
                            output[k] = dict(group=group, status="HYPOTHESIS")
                segment = []
    return output
