"""Локальная SQLite. Разбор отделён от изменяемого решения аналитика."""
from contextlib import contextmanager
from datetime import UTC, datetime
import json
from pathlib import Path
import sqlite3

from tools.incident_intelligence.cards import TRANSITIONS
from tools.vnext.contracts import canonical_digest
from .analysis import validate_window

KINDS = ("conn", "http", "dns")
PAGE_SIZE = 30
SCHEMA = """
CREATE TABLE IF NOT EXISTS studies(
 id TEXT PRIMARY KEY, name TEXT NOT NULL, created_at TEXT NOT NULL,
 shared INTEGER NOT NULL, sources TEXT NOT NULL, source_digest TEXT, status TEXT NOT NULL,
 stage TEXT NOT NULL, error TEXT, metrics TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS events(
 study_id TEXT NOT NULL REFERENCES studies(id), id TEXT NOT NULL, sensor TEXT NOT NULL,
 kind TEXT NOT NULL, uid TEXT, ts REAL NOT NULL, bucket INTEGER NOT NULL,
 brief TEXT NOT NULL, record TEXT NOT NULL, PRIMARY KEY(study_id,id)
);
CREATE INDEX IF NOT EXISTS event_time ON events(study_id,ts,id);
CREATE INDEX IF NOT EXISTS event_window ON events(study_id,sensor,bucket,ts,id);
CREATE INDEX IF NOT EXISTS event_uid ON events(study_id,sensor,uid,kind);
CREATE TABLE IF NOT EXISTS windows(
 study_id TEXT NOT NULL REFERENCES studies(id), id TEXT NOT NULL,
 data TEXT NOT NULL, checksum TEXT NOT NULL, PRIMARY KEY(study_id,id)
);
CREATE TABLE IF NOT EXISTS cases(
 study_id TEXT NOT NULL, id TEXT NOT NULL, window_id TEXT NOT NULL, start TEXT NOT NULL,
 created_at TEXT NOT NULL, updated_at TEXT NOT NULL, risk TEXT NOT NULL, status TEXT NOT NULL,
 version INTEGER NOT NULL, summary TEXT NOT NULL, checksum TEXT NOT NULL, PRIMARY KEY(study_id,id),
 UNIQUE(study_id,window_id), FOREIGN KEY(study_id,window_id) REFERENCES windows(study_id,id)
);
CREATE TABLE IF NOT EXISTS signals(
 study_id TEXT NOT NULL, id TEXT NOT NULL, window_id TEXT NOT NULL, start TEXT NOT NULL,
 decision TEXT NOT NULL, kinds TEXT NOT NULL, data TEXT NOT NULL, checksum TEXT NOT NULL,
 PRIMARY KEY(study_id,id), FOREIGN KEY(study_id,window_id) REFERENCES windows(study_id,id)
);
CREATE INDEX IF NOT EXISTS signal_time ON signals(study_id,start,id);
CREATE TABLE IF NOT EXISTS changes(
 study_id TEXT NOT NULL, case_id TEXT NOT NULL, version INTEGER NOT NULL, at TEXT NOT NULL,
 action TEXT NOT NULL, text TEXT NOT NULL, note_id TEXT, PRIMARY KEY(study_id,case_id,version),
 FOREIGN KEY(study_id,case_id) REFERENCES cases(study_id,id)
);
"""


class InvalidData(ValueError):
    """Сообщение без содержимого журнала и локальных путей."""


class Conflict(Exception):
    pass


class Missing(Exception):
    pass


def now(ts=None):
    value = datetime.now(UTC) if ts is None else datetime.fromtimestamp(ts, UTC)
    return value.isoformat(timespec="microseconds").replace("+00:00", "Z")


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


@contextmanager
def connection(path: Path, *, write=False):
    db = sqlite3.connect(path, timeout=5)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA foreign_keys=ON")
        if write:
            db.execute("BEGIN IMMEDIATE")
        else:
            db.execute("BEGIN")
        yield db
        db.commit()
    finally:
        db.close()  # Путь исключения откатывает незавершённую транзакцию.


def initialize(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with connection(path) as db:
        db.executescript("PRAGMA journal_mode=WAL;\n" + SCHEMA)
        # Локальный запуск с одним рабочим процессом. Полузаписанных окон нет.
        db.execute("""UPDATE studies SET status='failed',stage='Обработка прервана',
                      error='Приложение было остановлено. Запустите анализ повторно.'
                      WHERE status='running'""")


def one(db, sql, params):
    row = db.execute(sql, params).fetchone()
    if row is None:
        raise Missing("Запись не найдена в этом исследовании.")
    return row


def event_id(record):
    # Переименование файла не меняет ни его байты, ни положение записи.
    return canonical_digest({k: v for k, v in record.items() if k != "source_name"})


def stored(text, checksum=None):
    try:
        value = json.loads(text)
        if checksum is not None:
            integrity(canonical_digest(value) == checksum)
        return value
    except (ValueError, RecursionError) as exc:
        raise Conflict("Не удалось прочитать сохранённые данные.") from exc


def study(row):
    result = dict(row)
    result["shared"] = bool(result["shared"])
    checksum = result.pop("source_digest")
    integrity(checksum)
    sources = stored(result["sources"], checksum)
    hashes = sorted(s["sha256"] for s in sources)
    integrity(canonical_digest(["zeek-v1", result["shared"], hashes]) == row["id"])
    counts = {k: sum(s["accepted"] for s in sources if s["kind"] == k) for k in KINDS}
    rejected = sum(s["rejected"] for s in sources)
    active = [s for s in sources if s["accepted"]]
    limitations = ["Полнота захвата неизвестна. Отсутствие сигнала не исключает инцидент."]
    missing = [k for k in KINDS if not any(s["kind"] == k for s in sources)]
    if missing:
        limitations.append("Нет журналов " + ", ".join(missing) + ".")
    for s in sources:
        if not s["accepted"]:
            limitations.append(f"В файле {s['name']} нет пригодных событий.")
    if rejected:
        limitations.append("Повреждённые записи исключены. Наблюдение неполное.")
    if len(active) > 1:
        if not result["shared"]:
            limitations.append("Захваты изолированы. Порядок между файлами не установлен.")
        elif max(s["start"][:16] for s in active) > min(s["end"][:16] for s in active):
            limitations.append("Минутные диапазоны всех источников не пересекаются. Возможны пропуски связей.")
    metrics = dict(signal_count=0, positive_count=0, case_count=0, window_count=0,
                   uncertain_links=0, duration_ms=None) | stored(result.pop("metrics"))
    return result | dict(sources=sources, source_count=len(sources), counts=counts,
                         event_count=sum(counts.values()), rejected=rejected,
                         start=min((s["start"] for s in active), default=None),
                         end=max((s["end"] for s in active), default=None),
                         limitations=limitations) | metrics


def get_study(db, sid):
    return study(one(db, "SELECT * FROM studies WHERE id=?", (sid,)))


def page_rows(db, table, clauses, args, order, page, columns, render):
    # Таблица, выражения и порядок задаются только кодом маршрутов.
    query = f" FROM {table} WHERE " + " AND ".join(clauses)
    total = db.execute("SELECT COUNT(*)" + query, args).fetchone()[0]
    rows = db.execute(f"SELECT {columns}" + query + f" ORDER BY {order} LIMIT ? OFFSET ?",
                      [*args, PAGE_SIZE, (page - 1) * PAGE_SIZE])
    return dict(items=[render(row) for row in rows], total=total, page=page, page_size=PAGE_SIZE)


def integrity(condition):
    if not condition:
        raise Conflict("Нарушена целостность данных. Проверьте локальную базу и исходные журналы.")


def read_event(row, sources):
    record = stored(row["record"])
    integrity(isinstance(record, dict) and event_id(record) == row["id"])
    source = sources.get(record["source_id"])
    integrity(source and source["sha256"] == record["sha256"] and source["sensor"] == row["sensor"]
              and source["kind"] == row["kind"] == record["kind"]
              and row["ts"] == record["fields"]["ts"] and row["uid"] == record["fields"].get("uid")
              and row["bucket"] == row["ts"] // 60
              and record["sensor"] == row["sensor"] and record["source_name"] == source["name"]
              and record["ts"] == now(row["ts"]))
    record["id"] = row["id"]
    integrity(stored(row["brief"]) == {key: record[key] for key in BRIEF_FIELDS})
    return record


def brief(row, sources):
    record = read_event(row, sources)
    return {key: record[key] for key in BRIEF_FIELDS}


def get_event(db, study_data, eid):
    row = one(db, "SELECT * FROM events WHERE study_id=? AND id=?", (study_data["id"], eid))
    return read_event(row, {s["id"]: s for s in study_data["sources"]})


def window_detail(db, study_data, wid):
    row = one(db, "SELECT * FROM windows WHERE study_id=? AND id=?", (study_data["id"], wid))
    value = stored(row["data"], row["checksum"])
    integrity(isinstance(value, dict) and value.get("id") == wid)
    refs = value.get("event_ids")
    integrity(isinstance(refs, list) and all(isinstance(e, str) for e in refs))
    integrity(0 < len(refs) <= 500 and len(refs) == len(set(refs)))
    sources = {s["id"]: s for s in study_data["sources"]}
    markers = ",".join("?" for _ in refs)
    rows = db.execute(f"SELECT * FROM events WHERE study_id=? AND id IN ({markers}) ORDER BY ts,id",
                      [study_data["id"], *refs])
    events = [brief(event, sources) for event in rows]
    integrity(len(events) == len(refs))
    try:
        validate_window(value, events)
    except ValueError as exc:
        raise Conflict("Разорвана связь между событиями и результатами анализа.") from exc
    for signal in value["signals"]:
        expected = case_id(study_data["id"], wid) if value["candidate"] else None
        integrity(signal.get("window_id") == wid and signal.get("case_id") == expected)
    return value, events


BRIEF_FIELDS = ("id", "kind", "line", "byte_offset", "offset", "source_id", "source_name",
                "uid", "ts", "src", "dst", "summary")


def signal_row(row):
    signal = stored(row["data"], row["checksum"])
    integrity(all(signal[key] == row[key] for key in ("id", "window_id", "decision", "start"))
              and ",".join(signal["kinds"]) == row["kinds"])
    return signal


def case_row(row):
    integrity(row["status"] in TRANSITIONS and row["id"] == case_id(row["study_id"], row["window_id"]))
    return stored(row["summary"], row["checksum"]) | {key: row[key] for key in (
        "id", "window_id", "start", "created_at", "updated_at", "status", "version", "risk")}


def case_detail(db, sid, cid):
    case = case_row(one(db, "SELECT * FROM cases WHERE study_id=? AND id=?", (sid, cid)))
    study_data = get_study(db, sid)
    window, events = window_detail(db, study_data, case["window_id"])
    integrity(window["candidate"] and cid == case_id(sid, window["id"])
              and window["risk"] == case["risk"] and window["start"] == case["start"]
              and all(case.get(key) == value for key, value in window["summary"].items()))
    history, notes = [], {}
    for row in db.execute("""SELECT version,at,action,text,note_id FROM changes
                             WHERE study_id=? AND case_id=? ORDER BY version""", (sid, cid)):
        history.append(dict(row))
        if row["note_id"]:
            notes[row["note_id"]] = dict(id=row["note_id"], text=row["text"], updated_at=row["at"])
    integrity(len(history) == case["version"])
    return case | dict(study_id=sid, events=events, notes=list(notes.values()), history=history,
                       transitions=sorted(TRANSITIONS[case["status"]]),
                       limitations=study_data["limitations"] + window["limitations"],
                       **{k: window[k] for k in ("supporting", "contradicting", "signals",
                                                  "reconstruction", "risk_reason")})


def case_id(sid, wid):
    return canonical_digest([sid, wid])


def change_case(db, sid, cid, change):
    current = one(db, "SELECT version,status FROM cases WHERE study_id=? AND id=?", (sid, cid))
    if current["version"] != change.version:
        raise Conflict("Дело уже изменено. Обновите карточку перед сохранением.")
    status = current["status"]
    version = current["version"] + 1
    at = now()
    note_id = change.note_id
    if change.status:
        if change.status not in TRANSITIONS[status]:
            raise InvalidData("Этот переход состояния недоступен.")
        action, text = "Изменён статус", status + " → " + change.status
        status = change.status
    else:
        text = change.text
        if note_id:
            one(db, "SELECT 1 FROM changes WHERE study_id=? AND case_id=? AND note_id=?",
                (sid, cid, note_id))
            action = "Изменена заметка"
        else:
            action, note_id = "Добавлена заметка", str(version)
    updated = db.execute("""UPDATE cases SET version=?,status=?,updated_at=?
                            WHERE study_id=? AND id=? AND version=?""",
                         (version, status, at, sid, cid, change.version))
    if updated.rowcount != 1:
        raise Conflict("Конфликт версий дела.")
    db.execute("INSERT INTO changes VALUES (?,?,?,?,?,?,?)", (sid, cid, version, at, action, text, note_id))
    return case_detail(db, sid, cid)
