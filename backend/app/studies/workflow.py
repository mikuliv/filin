"""Анализ из неизменяемого импорта с одной транзакцией публикации результатов."""
from itertools import groupby
import json
from tempfile import TemporaryFile
from time import perf_counter

from tools.vnext.contracts import canonical_digest
from .analysis import analyze_window
from .storage import (KINDS, Conflict, InvalidData, case_id, connection, encode,
                      get_study, integrity, now, read_event, stored)

VERSION = "Zeek → vNext → C · 1"
MAX_WINDOW = 500
MAX_WINDOWS = 1000
MAX_OUTPUT = 512 * 1024**2


def start_analysis(path, sid):
    with connection(path, write=True) as db:
        study = get_study(db, sid)
        if not study["event_count"]:
            raise InvalidData("Нет записей для анализа.")
        if db.execute("SELECT 1 FROM studies WHERE status='running'").fetchone():
            raise Conflict("Уже выполняется анализ. Дождитесь его окончания.")
        db.execute("""UPDATE studies SET status='running',stage='Проверка источников',error=NULL
                      WHERE id=?""", (sid,))
        return get_study(db, sid)


def batches(db, study):
    sources = {s["id"]: s for s in study["sources"]}
    # UID имеет смысл только в объявленной области захвата. Число совпадений
    # берём по всей области, включая соединения из других временных окон.
    cursor = db.execute("""WITH counts AS (
                        SELECT sensor,uid,count(*) AS n FROM events
                        WHERE study_id=? AND kind='conn' AND uid IS NOT NULL GROUP BY sensor,uid)
                        SELECT e.*,coalesce(c.n,0) AS conn_count FROM events e
                        LEFT JOIN counts c ON c.sensor=e.sensor AND c.uid=e.uid
                        WHERE study_id=? ORDER BY e.sensor,bucket,e.ts,e.id""", (study["id"], study["id"]))
    for _, rows in groupby(cursor, lambda r: (r["sensor"], r["bucket"])):
        batch = []
        for row in rows:
            if len(batch) == MAX_WINDOW:
                raise InvalidData("В интервале 60 с больше 500 записей. Выберите менее плотный захват.")
            event = read_event(row, sources)
            event.update(ts=row["ts"], conn_count=row["conn_count"])
            batch.append(event)
        yield batch


def prepare(result, sid, batch):
    refs = {event["id"] for event in batch}
    wid = result["id"]
    integrity(set(result["event_ids"]) == refs and len(result["event_ids"]) == len(refs))
    positive = any(s["decision"] == "POSITIVE" for s in result["signals"])
    card = result.get("candidate")
    supporting = set(result["supporting"])
    contrary = set(result["contradicting"])
    integrity(supporting <= refs and contrary <= refs and not supporting & contrary)
    if card:
        integrity(positive and supporting and card["incident_status"] == "CANDIDATE")
    for signal in result["signals"]:
        integrity(set(signal["event_ids"]) <= refs)
        if signal["decision"] == "POSITIVE":
            integrity(signal["event_ids"])
        signal.update(window_id=wid, start=result["start"], end=result["end"],
                      kinds=sorted({e["kind"] for e in batch if e["id"] in signal["event_ids"]}),
                      case_id=case_id(sid, wid) if card else None)
    if card:
        entities = sorted({ip for e in batch for ip in (e["src"], e["dst"])})
        services = sorted({str(e["fields"]["service"]) for e in batch if e["fields"].get("service")})
        missing = sorted(set(KINDS) - {e["kind"] for e in batch})
        result["summary"] = dict(title=result["title"], end=result["end"], entities=entities,
                                 services=services, missing=missing, algorithm=VERSION)
    return result


def publish(db, sid, stream, metrics, started):
    # Дело закреплено за исходным окном. Повтор не переписывает ручные решения.
    existing = {r[0] for r in db.execute("SELECT id FROM cases WHERE study_id=?", (sid,))}
    db.execute("DELETE FROM signals WHERE study_id=?", (sid,))
    db.execute("""DELETE FROM windows WHERE study_id=? AND id NOT IN
                  (SELECT window_id FROM cases WHERE study_id=?)""", (sid, sid))
    stamp = now()
    for line in stream:
        result = json.loads(line)
        wid, start = result["id"], result["start"]
        checksum = canonical_digest(result)
        cid = case_id(sid, wid)
        if cid in existing:
            saved = db.execute("""SELECT w.checksum,w.data,c.summary,c.checksum AS case_checksum
                                  FROM windows w JOIN cases c ON w.study_id=c.study_id AND w.id=c.window_id
                                  WHERE w.study_id=? AND w.id=? AND c.id=?""", (sid, wid, cid)).fetchone()
            if (not saved or saved["checksum"] != checksum
                    or stored(saved["data"], checksum) != result
                    or stored(saved["summary"], saved["case_checksum"]) != result.get("summary")):
                raise Conflict("Основания существующего дела изменились. Прежняя версия сохранена.")
            existing.remove(cid)
        else:
            db.execute("INSERT INTO windows VALUES(?,?,?,?)", (sid, wid, line.strip(), checksum))
            if result.get("candidate"):
                db.execute("INSERT INTO cases VALUES(?,?,?,?,?,?,?,'NEW',1,?,?)",
                           (sid, cid, wid, start, stamp, stamp, result["risk"], encode(result["summary"]),
                            canonical_digest(result["summary"])))
                db.execute("INSERT INTO changes VALUES(?,?,1,?,?,?,NULL)",
                           (sid, cid, stamp, "Создан кандидат", result["title"]))
        for signal in result["signals"]:
            db.execute("INSERT INTO signals VALUES(?,?,?,?,?,?,?,?)",
                       (sid, signal["id"], wid, start, signal["decision"],
                        ",".join(signal["kinds"]), encode(signal), canonical_digest(signal)))
    integrity(not existing)
    metrics["duration_ms"] = round((perf_counter() - started) * 1000, 2)
    db.execute("""UPDATE studies SET status='ready',stage='Анализ завершён',metrics=?
                  WHERE id=?""", (encode(metrics), sid))


def run_analysis(path, sid):
    started = perf_counter()
    metrics = dict(signal_count=0, positive_count=0, case_count=0, window_count=0, uncertain_links=0)
    try:
        # Временный поток отделяет долгие вычисления от короткой транзакции.
        # При исключении закрывается без публикации частичных результатов.
        with TemporaryFile(mode="w+", encoding="utf-8", newline="\n", dir=path.parent) as spool:
            with connection(path) as db:
                study = get_study(db, sid)
                seen = 0
                for index, batch in enumerate(batches(db, study), 1):
                    if index > MAX_WINDOWS:
                        raise InvalidData("Больше 1 000 окон. Разделите журналы по времени.")
                    if index == 1 or index % 5 == 0:
                        with connection(path, write=True) as progress:
                            progress.execute("UPDATE studies SET stage=? WHERE id=?",
                                             (f"Разбор окна {index} · обработано событий {seen}", sid))
                    result = prepare(analyze_window(batch, study["sources"]), sid, batch)
                    spool.write(encode(result) + "\n")
                    if spool.tell() > MAX_OUTPUT:
                        raise InvalidData("Результат превысил 512 МиБ. Разделите журналы по времени.")
                    seen += len(batch)
                    metrics["window_count"] += 1
                    metrics["case_count"] += int(bool(result.get("candidate")))
                    metrics["uncertain_links"] += result["uncertain_links"]
                    metrics["signal_count"] += len(result["signals"])
                    metrics["positive_count"] += sum(s["decision"] == "POSITIVE" for s in result["signals"])
                integrity(seen == study["event_count"])
            spool.seek(0)
            with connection(path, write=True) as db:
                publish(db, sid, spool, metrics, started)
    except Exception as exc:
        # Не раскрываем локальные пути, содержимое записей и детали SQLite.
        message = str(exc) if isinstance(exc, (InvalidData, Conflict)) else (
            "Ошибка обработки данных. Проверьте формат журналов и доступность локальной базы.")
        with connection(path, write=True) as db:
            db.execute("UPDATE studies SET status='failed',stage='Анализ прерван',error=? WHERE id=?",
                       (message, sid))
