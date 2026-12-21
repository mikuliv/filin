"""Офлайн-сверка зафиксированного корпуса. Запуск из корня проекта."""

from collections import Counter
from pathlib import Path
import sys
from ml.experiments.b1317.audit import OUT, ROOT, sha, read
from ml.experiments.b1317.observations import DATA, CACHE, verify, joins, lab, vector
from tools.vnext.telemetry import verify_digest
from .analytical import summarize
from .identity import check, digest, encode

REV = "ae4d805d03dde96256d40a6243c71c491210ed39"
METHODS = {"D0", "D1", "D2", "D3", "D4", "D5", "C5-R"}


def adapt(x, pred, legacy, lock):
    obs = x["obs"]
    key = obs["bundle_id"]
    check(
        key == pred["id"] == legacy["id"] and pred["group"] == x["group"], "ownership"
    )
    check(
        set(pred["pred"]) == METHODS and pred["pred"]["D1"] == x["native"][:2],
        "methods",
    )
    rows = []
    for method, (score, state) in pred["pred"].items():
        probability = method in ("D2", "D3", "D4", "C5-R")
        if method in ("D0", "D2", "D3", "D4", "C5-R"):
            check(int(score >= 0.5) == state, "threshold")
        if method == "C5-R":
            features, origin = legacy["x"], lock["history"]
        elif method == "D1":
            features = lab.build_feature_bundle(
                obs,
                x["events"],
                interaction_graph=lab.build_interaction_graph([obs], [x["events"]]),
            )
            origin = "vNext." + REV
        elif method == "D0":
            features, origin = {}, "constant"
        else:
            features = {
                k: x["v"][k] for k in lock["compact" if method == "D4" else "features"]
            }
            origin = lock["checks"]["models.joblib"]
        row = dict(
            schema_version="analytical_result_v1",
            observation_id=key,
            detector_id=method,
            detector_version=REV,
            configuration=digest(lock),
            model_origin=origin,
            feature_set=method + "." + digest(sorted(features)),
            applicability="APPLICABLE",
            decision={-1: "ABSTAIN", 0: "NEGATIVE", 1: "POSITIVE"}[state],
            score=score,
            semantics=(
                "UNCALIBRATED_PROBABILITY"
                if probability
                else "ANOMALY" if method == "D5" else "RAW"
            ),
            calibration="UNCALIBRATED" if probability else "UNKNOWN",
            threshold=0.5 if method in ("D0", "D2", "D3", "D4", "C5-R") else None,
            coverage="PARTIAL",
            reasons=x["native"][2] if state == -1 else [],
            quality="LIMITED",
            missing=["auth", "dns", "history"],
            contradictions=[
                k
                for k, (_, s) in pred["pred"].items()
                if "D2" not in (method, k) and state >= 0 and s >= 0 and state != s
            ],
            limitations=["Только лабораторный HTTP", "Нет целевой калибровки"],
            evidence=[e["event_id"] for e in obs["event_refs"]],
            window={k: obs["window"][k] for k in ("start", "end")},
            checksums=dict(
                features=digest(features),
                observation=obs["canonical_digest"],
                output=digest([key, method, score, state]),
            ),
        )
        # Архивная оценка остаётся в score и checksums.output. Для переноса
        # порогового решения на неполную телеметрию оснований нет.
        if method == "D2":
            row.update(decision="ABSTAIN", reasons=["partial_flow_coverage"])
        rows.append(dict(row, id=digest(row)))
    return rows


def check_record(event, ref, raw, index, line, run):
    verify_digest(event)
    provenance = event["provenance"]
    artifact = provenance["raw_evidence"]
    payload = event["payload"]
    http = event["event_type"] == "http.request"
    name = "http.log" if http else "conn.log"
    check(
        ref == {k: event[k] for k in ("event_id", "canonical_digest")}
        and artifact["locator"] == f"{run}/raw/{name}"
        and artifact["record_offset"] == index
        and all(artifact[k] == raw[k] for k in ("evidence_id", "sha256"))
        and provenance["source_record_id"] == f"{raw['evidence_id']}:{index}",
        "record ownership",
    )
    parsed = lab.canonical_digest(line)
    a, b = provenance["transformation_chain"]
    check(
        (a["stage"], a["input_digest"], a["output_digest"])
        == ("parsed", raw["sha256"], parsed)
        and (b["stage"], b["input_digest"], b["output_digest"])
        == ("normalized", parsed, lab.canonical_digest(payload)),
        "transformation",
    )
    check(event["temporal"]["event_timestamp"] == lab._iso(line["ts"]), "event time")
    if http:
        check(
            payload["status_code"] == line["status_code"]
            and payload["method"] == line["method"]
            and payload["path"] == line["uri"]
            and payload["host"] == line["host"],
            "HTTP projection",
        )
    else:
        check(
            event["event_type"] == "network.flow"
            and payload["source"]["ip"] == line["id.orig_h"]
            and payload["destination"]["ip"] == line["id.resp_h"]
            and payload["bytes"] == line["orig_bytes"] + line["resp_bytes"],
            "flow projection",
        )


def windows():
    registry = read(OUT / "results.json")
    path = ROOT / "predictions.json"
    check(sha(path) == registry["predictions"], "prediction archive")
    preds = [p for p in read(path) if p["group"].startswith("run")]
    by_id = {p["id"]: p for p in preds}
    check(len(preds) == len(by_id) == 2980, "prediction coverage")
    lock = read(OUT.parent / "b812-lock.json")
    for i in range(2, 152):
        if i in registry["excluded"]:
            continue
        name = f"run{i:03}"
        folder = DATA / name
        cache, legacy = CACHE / (name + ".json"), ROOT / "legacy" / (name + ".json")
        check(
            sha(cache) == registry["cache"][cache.name]
            and sha(legacy) == registry["legacy"][legacy.name]
            and sha(folder / "receipt.json") == registry["receipts"][name],
            "archive",
        )
        files = verify(folder)["files"]
        for slot, (x, old, (_, pairs)) in enumerate(
            zip(read(cache), read(legacy), joins(folder), strict=True)
        ):
            obs = x["obs"]
            check(x["slot"] == slot and x["group"] == name, "slot")
            check(
                [r["sha256"] for r in obs["raw_evidence_refs"]]
                == [files[f] for f in ("conn.log", "http.log", "traffic.pcap")],
                "raw",
            )
            links = [
                [pi, ci, hi, c["uid"], lab.canonical_digest(c), lab.canonical_digest(h)]
                for (ci, c), (hi, h), pi in pairs
            ]
            check(x["links"] == links, "offsets")
            verify_digest(obs)
            verify_digest(x["context"])
            for j, (event, ref) in enumerate(
                zip(x["events"], obs["event_refs"], strict=True)
            ):
                index, line = pairs[j // 2][j % 2]
                check_record(
                    event, ref, obs["raw_evidence_refs"][j % 2], index, line, name
                )
            check(len(x["events"]) == 2 * len(pairs), "event coverage")
            check(
                vector(x["events"], obs["window"]["end"]) == (x["v"], x["q"]), "vector"
            )
            pred = by_id.pop(obs["bundle_id"])
            rows = adapt(x, pred, old, lock)
            report = summarize(rows)
            check(pred["y"] == 0, "evaluation population")
            yield dict(
                run=name,
                slot=slot,
                receipt=registry["receipts"][name],
                cache=registry["cache"][cache.name],
                legacy=registry["legacy"][legacy.name],
                archive=registry["predictions"],
                offsets=[r[:3] for r in links],
                raw=obs["raw_evidence_refs"],
                context=x["context"]["fact_id"],
                results=rows,
                report=report,
            )
    check(not by_id, "orphan predictions")


def main(path):
    counts = Counter()
    reasons = Counter()
    with Path(path).open("x", encoding="utf8") as out:
        for record in windows():
            out.write(encode(record) + "\n")
            counts["windows"] += 1
            counts["results"] += len(record["results"])
            counts[record["report"]["category"]] += 1
            pos = record["report"]["methods"].get("POSITIVE", [])
            counts.update(pos)
            neg = record["report"]["methods"].get("NEGATIVE", [])
            if {"D2", "D3"} <= set(pos + neg):
                counts["pair_conflict"] += ("D2" in pos) != ("D3" in pos)
                counts["pair_negative"] += {"D2", "D3"} <= set(neg)
            else:
                counts["pair_unavailable"] += 1
            for row in record["results"]:
                if row["decision"] == "ABSTAIN":
                    counts[row["detector_id"] + "_abstain"] += 1
                    reasons.update(row["reasons"])
    print(encode(dict(counts=counts, reasons=reasons)))


if __name__ == "__main__":
    main(sys.argv[1])
