"""Предварительный разбор файлов. Имена используются только для отображения."""
from collections import Counter
import hashlib
from pathlib import PureWindowsPath

from tools.vnext.contracts import canonical_digest
from .storage import BRIEF_FIELDS, Conflict, InvalidData, connection, encode, event_id, get_study, now
from .zeek import parse

MAX_FILE = 32 * 1024**2
MAX_TOTAL = 64 * 1024**2
MAX_RECORDS = 100_000
MAX_DIAGNOSTICS = 16
MAX_IMPORT_BYTES = 512 * 1024**2


def fingerprint(file):
    name = file.filename or ""
    if (not name.strip() or len(name) > 160 or name != PureWindowsPath(name).name
            or name in (".", "..") or ":" in name or any(ord(char) < 32 for char in name)):
        raise InvalidData("Ожидается имя файла без пути.")
    digest = hashlib.sha256()
    size = 0
    while part := file.file.read(128 * 1024):
        size += len(part)
        if size > MAX_FILE:
            raise InvalidData("Размер файла превышает 32 МиБ.")
        digest.update(part)
    file.file.seek(0)
    return dict(name=name, size=size, sha256=digest.hexdigest())


def describe(kind, fields):
    keys = {"conn": ("proto", "service", "conn_state"),
            "http": ("method", "host", "uri", "status_code"),
            "dns": ("query", "qtype_name", "rcode")}
    return " ".join(str(fields[k]) for k in keys[kind] if fields.get(k) is not None)[:250]


def add_source(db, sid, source, stream, remaining, budget):
    from_ts = to_ts = None
    errors = Counter()
    for row in parse(stream):
        if source["accepted"] + source["rejected"] >= remaining:
            raise InvalidData("Слишком много записей. Разделите набор на части до 100 000 строк.")
        if row.error:
            source["rejected"] += 1
            errors[row.error] += 1
            if len(source["diagnostics"]) < MAX_DIAGNOSTICS:
                source["diagnostics"].append(dict(line=row.line, reason=row.error))
            continue
        if source["kind"] not in ("unknown", row.kind) or source["format"] not in ("unknown", row.format):
            raise InvalidData("Разделите разные типы и форматы журналов по файлам.")
        source.update(kind=row.kind, format=row.format)
        if row.fields is None:  # Распознанный заголовок, в том числе журнал без событий.
            continue
        f = row.fields
        ts = f["ts"]
        rec = dict(source_id=source["id"], source_name=source["name"], sensor=source["sensor"],
                   sha256=source["sha256"], kind=row.kind, line=row.line, offset=row.offset,
                   byte_offset=row.byte_offset, raw=row.raw, fields=f, ts=now(ts), uid=f.get("uid"),
                   src=f["id.orig_h"], dst=f["id.resp_h"], summary=describe(row.kind, f))
        eid = event_id(rec)
        brief = {key: rec[key] for key in BRIEF_FIELDS if key != "id"}
        encoded = encode(rec)
        summary = encode(brief | {"id": eid})
        # Длинные имена полей TSV повторяются в каждой нормализованной записи.
        budget -= len(encoded.encode()) + len(summary.encode())
        if budget < 0:
            raise InvalidData("Объём записей после разбора превышает 512 МиБ. Разделите журналы.")
        db.execute("INSERT INTO events VALUES(?,?,?,?,?,?,?,?,?)",
                   (sid, eid, source["sensor"], row.kind, rec["uid"], ts, int(ts // 60), summary, encoded))
        from_ts = ts if from_ts is None else min(from_ts, ts)
        to_ts = ts if to_ts is None else max(to_ts, ts)
        source["accepted"] += 1
    if from_ts is not None:
        source.update(start=now(from_ts), end=now(to_ts))
    source["errors"] = dict(errors)
    return budget


def ingest(path, name, shared, files):
    if not name.strip() or len(name) > 100 or any(ord(c) < 32 for c in name):
        raise InvalidData("Укажите название исследования длиной от 1 до 100 символов.")
    if not 1 <= len(files) <= 12:
        raise InvalidData("Выберите от 1 до 12 журналов.")
    sources = [fingerprint(f) for f in files]
    if sum(s["size"] for s in sources) > MAX_TOTAL:
        raise InvalidData("Суммарный размер журналов превышает 64 МиБ.")
    hashes = sorted(s["sha256"] for s in sources)
    if len(set(hashes)) != len(hashes):
        raise InvalidData("В наборе повторяется один и тот же файл.")
    shared = bool(shared and len(files) > 1)
    sid = canonical_digest(["zeek-v1", shared, hashes])
    stamp = now()
    with connection(path, write=True) as db:
        if db.execute("SELECT 1 FROM studies WHERE id=?", (sid,)).fetchone():
            return get_study(db, sid) | {"duplicate": True}
        if db.execute("SELECT 1 FROM studies WHERE status='running'").fetchone():
            raise Conflict("Уже выполняется анализ. Дождитесь его окончания перед импортом.")
        db.execute("""INSERT INTO studies(id,name,created_at,shared,sources,status,stage)
                      VALUES (?,?,?,?,'[]','preview','Предварительная проверка')""",
                   (sid, name.strip(), stamp, shared))
        kinds = set()
        remaining, budget = MAX_RECORDS, MAX_IMPORT_BYTES
        for src, file in zip(sources, files, strict=True):
            source_id = canonical_digest([sid, src["sha256"]])
            src.update(id=source_id, sensor=sid if shared else source_id, imported_at=stamp,
                       kind="unknown", format="unknown", accepted=0, rejected=0, start=None, end=None,
                       diagnostics=[], transform="zeek-v1")
            budget = add_source(db, sid, src, file.file, remaining, budget)
            remaining -= src["accepted"] + src["rejected"]
            if src["kind"] == "unknown":
                reason = src["diagnostics"][0]["reason"] if src["diagnostics"] else "Файл пуст."
                raise InvalidData(f"Журнал {src['name']} не распознан. {reason}")
            if shared and src["kind"] in kinds:
                raise InvalidData("Для общего захвата выберите по одному файлу каждого типа.")
            kinds.add(src["kind"])
        db.execute("UPDATE studies SET sources=?,source_digest=? WHERE id=?",
                   (encode(sources), canonical_digest(sources), sid))
        return get_study(db, sid) | {"duplicate": False}
