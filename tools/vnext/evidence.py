"""Минимальные общие примитивы происхождения, идентификаторов и времени Filin vNext.

Модуль реализует проект A′: раздельные отношения derived_from/references,
уровневые идентификаторы без циклических зависимостей и строгую временную
семантику T1–T7. Это не фреймворк и не хранилище: только чистые функции.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import math
from typing import Any, Iterable

from .contracts import ContractError, canonical_digest


# Версия внешней семантической политики (contracts/vnext/semantic_policy_v1.json).
# Встраивается в новые v2-контракты; старые контракты ссылаются на неё извне.
SEMANTIC_POLICY_VERSION = "1.4.0"

STREAM_FITNESS_STATES = {"ON_TIME", "LATE_ACCEPTED", "TOO_LATE", "UNKNOWN_ORDER", "NOT_APPLICABLE"}
TEMPORAL_RELATIONS = {"PRECEDES", "SIMULTANEOUS", "OVERLAP_UNKNOWN", "UNKNOWN"}


@dataclass(frozen=True)
class ClockBound:
    """Доверенный вход адаптера для точного набора наблюдений, не поле JSON."""
    domain: str
    epsilon_seconds: float
    observations: frozenset[tuple[str, str]]
    provenance: str


def snapshot(rows):
    return frozenset((r["bundle_id"], r["canonical_digest"]) for r in rows)


@dataclass(frozen=True)
class CaptureOrder:
    """Свидетельство контроллера двух завершённых захватов в одном запуске."""
    observations: frozenset[tuple[str, str]]
    left: str
    right: str
    # Каноническая неизменяемая копия проверенных границ и ссылок.
    trace: str

    def basis(self, rows):
        if snapshot(rows) != self.observations or len(rows) != 2:
            raise ContractError("capture scope mismatch")
        windows = json.loads(self.trace)
        if [w["observation"] for w in windows] != [self.left, self.right]:
            raise ContractError("capture endpoint mismatch")
        return {"basis_kind": "capture_barrier", "source_refs": sorted([self.left, self.right]),
                "epsilon_seconds": None, "ordering_domain": windows[0]["session"],
                "captures": windows}


def validate_barrier(basis, left, right, refs):
    """Проверка структуры сертификата. Доверие требует сверки с живым контроллером."""
    try:
        a, b = basis["captures"]
        if (not a["session"] or a["session"] != b["session"] or basis["ordering_domain"] != a["session"]
                or not a["sensor"] or a["sensor"] != b["sensor"] or a["interface"] != b["interface"]
                or a["pcap_sha256"] == b["pcap_sha256"] or a["run"] == b["run"]
                or basis["epsilon_seconds"] is not None or a["stop_ns"] >= b["start_ns"]):
            raise ContractError("incompatible capture boundaries")
        for w, oid in ((a, left), (b, right)):
            if (not all(r["log"] in {"conn.log", "http.log"} and r["record"] and r["digest"]
                        for r in w["records"]) or w["interface"] != "eth0"):
                raise ContractError("invalid capture records")
            if (w["observation"] != oid or w["digest"] != refs[oid] or w["closed"] is not True
                    or not w["run"].startswith(w["session"] + "/") or not w["records"]
                    or type(w["start_ns"]) is not int or type(w["stop_ns"]) is not int
                    or not 0 <= w["start_ns"] < w["stop_ns"]):
                raise ContractError("invalid capture scope")
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise ContractError("invalid capture barrier") from exc


def capture_basis(order, rows, epsilon):
    if not isinstance(order, CaptureOrder):
        return None
    if epsilon is not None:
        raise ContractError("cannot combine capture and clock guarantees")
    basis = order.basis(rows)
    validate_barrier(basis, order.left, order.right, dict(order.observations))
    for window in basis["captures"]:
        obs = next(row for row in rows if row["bundle_id"] == window["observation"])
        if (set(obs["telemetry_capability_refs"]) - {"network.flow", "http.request"}
                or {window["pcap_sha256"], *(r["record"].split(":")[0].removeprefix("raw_")
                                              for r in window["records"])}
                - {r["sha256"] for r in obs["raw_evidence_refs"]}):
            raise ContractError("capture sources mismatch")
        if sorted(r["event"] for r in window["records"]) != sorted(r["event_id"] for r in obs["event_refs"]):
            raise ContractError("capture event mismatch")
    return basis


def resolve_clock_guarantee(
    observations: Iterable[dict[str, Any]],
    clock_guarantees: dict[str, ClockBound] | None,
    requested_epsilon_seconds: float | None = None,
) -> tuple[float | None, str | None]:
    """Возвращает epsilon только для подтверждённого общего event-time домена.

    Переданный вызывающим кодом epsilon является лишь более осторожным
    допуском и сам по себе не доказывает синхронизацию часов.
    """
    rows = list(observations)
    if any(not row.get("temporal_summary", {}).get("event_time") for row in rows):
        return None, None
    domains = {row.get("window", {}).get("ordering_domain") for row in rows}
    if len(domains) != 1 or None in domains or not isinstance(clock_guarantees, dict):
        return None, None
    domain = next(iter(domains))
    guarantee = clock_guarantees.get(domain)
    if (not isinstance(guarantee, ClockBound) or not domain or guarantee.domain != domain
            or not isinstance(guarantee.provenance, str) or not guarantee.provenance.strip()
            or guarantee.observations != snapshot(rows)):
        return None, None
    guaranteed = guarantee.epsilon_seconds
    if type(guaranteed) not in (int, float) or not math.isfinite(guaranteed) or guaranteed < 0:
        return None, None
    if requested_epsilon_seconds is None:
        return guaranteed, domain
    requested = float(requested_epsilon_seconds)
    if not math.isfinite(requested) or requested < 0:
        raise ContractError("clock epsilon must be finite and non-negative")
    return max(guaranteed, requested), domain


def parse_time(value: str) -> datetime:
    """Нормализованный момент времени; строка обязана нести часовой пояс."""
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, ValueError) as exc:
        raise ContractError("invalid timestamp") from exc
    if parsed.tzinfo is None:
        raise ContractError("timestamps must include timezone")
    return parsed.astimezone(timezone.utc)


def to_iso(moment: datetime) -> str:
    """Каноническая UTC-формулировка нормализованного момента."""
    return moment.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def observation_extent(observation: dict[str, Any]) -> tuple[datetime, datetime]:
    """Экстент окна наблюдения как нормализованные моменты (не строки)."""
    window = observation["window"]
    start, end = parse_time(window["start"]), parse_time(window["end"])
    if start > end:
        raise ContractError("observation window is reversed")
    return start, end


def interval_relation(left: tuple[datetime, datetime], right: tuple[datetime, datetime],
                      epsilon_seconds: float | None) -> str:
    """Отношение экстентов по правилу T1.

    PRECEDES только при строгом зазоре больше epsilon. SIMULTANEOUS выводится
    только для точечных (в пределах epsilon) экстентов — близость границ
    длительных интервалов даёт OVERLAP_UNKNOWN. Без объявленного epsilon
    порядок не утверждается.
    """
    if epsilon_seconds is None or not math.isfinite(epsilon_seconds) or epsilon_seconds < 0:
        return "UNKNOWN"
    a1, a2 = left
    b1, b2 = right
    gap = (b1 - a2).total_seconds()
    reverse_gap = (a1 - b2).total_seconds()
    if gap > epsilon_seconds:
        return "PRECEDES"
    if reverse_gap > epsilon_seconds:
        return "PRECEDES_REVERSED"
    left_point = (a2 - a1).total_seconds() <= epsilon_seconds
    right_point = (b2 - b1).total_seconds() <= epsilon_seconds
    if left_point and right_point and abs((a1 - b1).total_seconds()) <= epsilon_seconds:
        return "SIMULTANEOUS"
    return "OVERLAP_UNKNOWN"


def temporal_basis(left_extent: tuple[datetime, datetime], right_extent: tuple[datetime, datetime],
                   epsilon_seconds: float, source_refs: list[str], *,
                   basis_kind: str = "event_time_extent",
                   domain: str | None = None) -> dict[str, Any]:
    """Обязательное основание временного отношения (T2)."""
    basis: dict[str, Any] = {
        "basis_kind": basis_kind,
        "left_extent": [to_iso(left_extent[0]), to_iso(left_extent[1])],
        "right_extent": [to_iso(right_extent[0]), to_iso(right_extent[1])],
        "epsilon_seconds": epsilon_seconds,
        "source_refs": sorted(source_refs),
    }
    if domain is not None:
        basis["ordering_domain"] = domain
    return basis


def derived_evidence_id(prefix: str, kind: str, value: Any, derived_from: Iterable[dict[str, Any]]) -> str:
    """Идентификатор производного свидетельства: содержимое + происхождение.

    Никогда не включает result_id или квалифицированные внешние ссылки —
    они строятся позже уровнем результата (инвариант антицикла §6 ТЗ).
    """
    if prefix not in {"cev", "ccx"}:
        raise ContractError("unsupported derived evidence prefix")
    origins = list(derived_from)
    if not origins:
        raise ContractError("derived evidence requires provenance")
    if any(not isinstance(ref, dict) or not ref.get("ref_type") for ref in origins):
        raise ContractError("invalid derived evidence provenance reference")
    ancestry = sorted(canonical_digest(ref) for ref in origins)
    return f"{prefix}_" + canonical_digest({"kind": kind, "value": value, "derived_from": ancestry})


def validate_evidence_graph(items: Iterable[dict[str, Any]]) -> None:
    """Проверяет ссылочную целостность и ацикличность derived_from (R1).

    Внутренние ссылки имеют ``ref_type=correlation_evidence`` и обязаны
    разрешаться в том же наборе. Остальные ссылки считаются внешними
    неизменяемыми входами и должны как минимум иметь тип ссылки.
    """
    rows = list(items)
    by_id: dict[str, dict[str, Any]] = {}
    for item in rows:
        evidence_id = item.get("evidence_id")
        if not isinstance(evidence_id, str) or not evidence_id or evidence_id in by_id:
            raise ContractError("duplicate or invalid evidence identifier")
        origins = item.get("derived_from")
        if not isinstance(origins, list) or not origins:
            raise ContractError("derived evidence requires provenance")
        if any(not isinstance(ref, dict) or not ref.get("ref_type") for ref in origins):
            raise ContractError("invalid derived evidence provenance reference")
        if len({canonical_digest(ref) for ref in origins}) != len(origins):
            raise ContractError("duplicate evidence provenance reference")
        by_id[evidence_id] = item

    dependencies: dict[str, list[str]] = {}
    for evidence_id, item in by_id.items():
        internal = []
        for ref in item["derived_from"]:
            if ref["ref_type"] != "correlation_evidence":
                continue
            target = ref.get("evidence_id")
            if target not in by_id:
                raise ContractError("unresolved derived evidence reference")
            internal.append(target)
        dependencies[evidence_id] = internal

    state: dict[str, int] = {}
    for start in sorted(by_id):
        if state.get(start) == 2:
            continue
        stack: list[tuple[str, bool]] = [(start, False)]
        while stack:
            evidence_id, exiting = stack.pop()
            if exiting:
                state[evidence_id] = 2
                continue
            if state.get(evidence_id) == 1:
                raise ContractError("cyclic derived evidence graph")
            if state.get(evidence_id) == 2:
                continue
            state[evidence_id] = 1
            stack.append((evidence_id, True))
            for ancestor in reversed(dependencies[evidence_id]):
                if state.get(ancestor) == 1:
                    raise ContractError("cyclic derived evidence graph")
                if state.get(ancestor) != 2:
                    stack.append((ancestor, False))


def extent_hull(extents: Iterable[tuple[datetime, datetime] | None]) -> list[str] | None:
    """Конвексная оболочка экстентов входов (T7); None при бессвременных входах."""
    present = [extent for extent in extents if extent is not None]
    if not present:
        return None
    return [to_iso(min(start for start, _ in present)), to_iso(max(end for _, end in present))]


def dependency_classes(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Диагностические классы общности происхождения (только отчётность).

    Классы объединяют свидетельства с пересекающимися derived_from-множествами.
    Это НЕ утверждение статистической зависимости или независимости: классы
    показывают общность происхождения и выявленное дублирование раздельно
    от любых выводов о поддержке.
    """
    parent = list(range(len(items)))

    def find(index: int) -> int:
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    ancestor_sets = [{canonical_digest(ref) for ref in item.get("derived_from", [])} for item in items]
    for left in range(len(items)):
        for right in range(left + 1, len(items)):
            if ancestor_sets[left] & ancestor_sets[right]:
                parent[find(left)] = find(right)
    groups: dict[int, list[str]] = {}
    for index, item in enumerate(items):
        groups.setdefault(find(index), []).append(item["evidence_id"])
    classes = []
    for members in sorted(groups.values(), key=lambda rows: (sorted(rows)[0], len(rows))):
        ordered = sorted(members)
        classes.append({"class_id": "dep_" + canonical_digest(ordered), "evidence_ids": ordered,
                        "shared_derivation": len(ordered) > 1})
    return classes


def assert_no_self_support(hypothesis_refs: list[str], evidence_items: Iterable[dict[str, Any]],
                           hypothesis_id: str) -> None:
    """R2: ни прямое, ни транзитивное evidence не зависит от своей гипотезы."""
    by_id = {item["evidence_id"]: item for item in evidence_items}
    state: dict[str, int] = {}
    for root in hypothesis_refs:
        if root not in by_id:
            raise ContractError("unresolved hypothesis evidence reference")
        stack: list[tuple[str, bool]] = [(root, False)]
        while stack:
            ref, exiting = stack.pop()
            if exiting:
                state[ref] = 2
                continue
            if state.get(ref) == 1:
                raise ContractError("cyclic hypothesis evidence graph")
            if state.get(ref) == 2:
                continue
            item = by_id[ref]
            if item.get("evidence_type") == "hypothesis" and item.get("linked_hypothesis") == hypothesis_id:
                raise ContractError("self-referential hypothesis evidence is forbidden")
            state[ref] = 1
            stack.append((ref, True))
            targets = []
            for origin in item.get("derived_from", []):
                target = origin if isinstance(origin, str) else origin.get("evidence_id") if isinstance(origin, dict) else None
                if target is None:
                    continue
                if target not in by_id:
                    raise ContractError("unresolved hypothesis evidence dependency")
                targets.append(target)
            for target in reversed(targets):
                if state.get(target) == 1:
                    raise ContractError("cyclic hypothesis evidence graph")
                if state.get(target) != 2:
                    stack.append((target, False))
