"""Потоковый разбор Zeek с координатами строк в исходном потоке байтов."""
from __future__ import annotations

import json
import math
import re
from codecs import BOM_UTF8
from dataclasses import dataclass
from datetime import datetime, timezone
from ipaddress import ip_address
from typing import BinaryIO, Iterator

from collectors.zeek_collector.parser import parse_zeek_record


@dataclass(frozen=True, slots=True)
class Record:
    kind: str
    line: int
    offset: int
    byte_offset: int
    raw: str = ""
    fields: dict | None = None
    error: str | None = None
    format: str = "unknown"


_SIGNATURES = {
    "conn": {"conn_state", "orig_bytes", "resp_bytes", "orig_pkts", "resp_pkts",
             "orig_ip_bytes", "resp_ip_bytes", "missed_bytes", "history"},
    "http": {"method", "uri", "status_code", "trans_depth", "request_body_len", "response_body_len"},
    "dns": {"query", "qtype", "qtype_name", "rcode", "rcode_name", "answers"},
}
_COUNTS = ("orig_bytes", "resp_bytes", "orig_pkts", "resp_pkts", "orig_ip_bytes", "resp_ip_bytes",
           "missed_bytes", "trans_depth", "request_body_len", "response_body_len", "status_code")
_DEFAULT_TYPES = {**dict.fromkeys(_COUNTS, "count"), "ts": "time", "duration": "interval",
                  "id.orig_p": "port", "id.resp_p": "port", "answers": "vector[string]"}
_MAX_FIELDS = 512
_HEADER = re.compile(rb"#(?:separator|set_separator|empty_field|unset_field|path|open|close|fields|types)\b")


def _unescape(text: str) -> str:
    if "\\x" not in text:
        return text
    data = re.sub(rb"\\x([0-9a-fA-F]{2})", lambda m: bytes([int(m[1], 16)]), text.encode())
    return data.decode("utf-8", errors="backslashreplace")


def _scalar(value: str, zeek_type: str):
    if zeek_type == "bool":
        if value not in ("T", "F"):
            raise ValueError("Ожидалось логическое значение T или F.")
        return value == "T"
    if zeek_type not in ("time", "interval", "double", "int", "count", "port"):
        return _unescape(value)
    try:
        if "_" in value or not value.isascii():
            raise ValueError
        if zeek_type in ("time", "interval", "double"):
            number = float(value)
            if not math.isfinite(number):
                raise ValueError
            return number
        number = int(value)
        if zeek_type == "int" and not -(2**63) <= number < 2**63:
            raise ValueError
        if zeek_type in ("port", "count") and not 0 <= number < 2**64:
            raise ValueError
        if zeek_type == "port" and number > 65535:
            raise ValueError
        return number
    except ValueError as exc:
        raise ValueError("Некорректное число в строке TSV.") from exc


@dataclass
class _TSV:
    separator: str = "\t"
    set_separator: str = ","
    empty: str = "(empty)"
    unset: str = "-"
    path: str | None = None
    names: tuple[str, ...] = ()
    types: tuple[str, ...] = ()
    invalid: bool = False

    def header(self, raw: str) -> str | None:
        if raw.startswith("#separator "):
            separator = _unescape(raw[len("#separator "):])
            if len(separator) != 1 or separator in "\r\n":
                raise ValueError("Некорректный разделитель #separator.")
            self.separator = separator
            return None
        key, sep, value = raw.partition(self.separator)
        if not sep or not value:
            raise ValueError("Некорректный заголовок Zeek TSV.")
        if key == "#path":
            if value not in _SIGNATURES:
                raise ValueError("Поддерживаются только журналы conn, http и dns.")
            self.path = value
            return value
        if key == "#fields":
            self.names = tuple(value.split(sep, _MAX_FIELDS))
            # Имена повторяются в каждой сохраняемой записи.
            if len(self.names) > _MAX_FIELDS or any(len(name.encode()) > 128 for name in self.names):
                raise ValueError("Допустимо до 512 полей TSV с именами до 128 байт.")
            if "" in self.names or len(set(self.names)) != len(self.names):
                raise ValueError("Пустые или повторяющиеся имена в #fields.")
            self.types = tuple(_DEFAULT_TYPES.get(name, "string") for name in self.names)
        elif key == "#types":
            self.types = tuple(value.split(sep, _MAX_FIELDS))
            if "" in self.types or len(self.types) != len(self.names):
                raise ValueError("Состав #types не соответствует #fields.")
        elif key == "#set_separator":
            self.set_separator = _unescape(value)
        elif key == "#empty_field":
            self.empty = value
        elif key == "#unset_field":
            self.unset = value
        elif key not in ("#open", "#close"):
            raise ValueError("Неизвестный заголовок Zeek TSV.")
        return None

    def _value(self, value: str, zeek_type: str):
        if value == self.unset:
            return None
        collection = zeek_type.startswith(("set[", "vector[")) and zeek_type.endswith("]")
        if value == self.empty:
            return [] if collection else ""
        if collection:
            item_type = zeek_type.split("[", 1)[1][:-1]
            return [_scalar(item, item_type) for item in value.split(self.set_separator)]
        return _scalar(value, zeek_type)

    def row(self, raw: str) -> dict:
        if self.invalid or not self.names or self.empty == self.unset:
            raise ValueError("Повреждён заголовок TSV или отсутствует #fields.")
        values = raw.split(self.separator, len(self.names))
        if len(values) != len(self.names):
            raise ValueError("Число столбцов в строке не соответствует #fields.")
        return {key: self._value(value, zeek_type)
                for key, value, zeek_type in zip(self.names, values, self.types, strict=True)}


def _unique(pairs: list) -> dict:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Повтор ключа в JSON.")
    return fields


def _check_json(value, depth=0):
    if depth > 32:
        raise ValueError("Слишком глубокая вложенность JSON.")
    if isinstance(value, dict):
        if len(value) > _MAX_FIELDS:
            raise ValueError("Допустимо до 512 полей JSON.")
        for key, item in value.items():
            key.encode()
            _check_json(item, depth + 1)
    elif isinstance(value, list):
        for item in value:
            _check_json(item, depth + 1)
    elif isinstance(value, str):
        value.encode()
    elif isinstance(value, float) and not math.isfinite(value):
        raise ValueError("Недопустимое число в JSON.")
    elif type(value) is int and not -(2**63) <= value < 2**64:
        raise ValueError("Целое число вне диапазона Zeek.")


def _json(raw: str) -> dict:
    try:
        fields = json.loads(raw, object_pairs_hook=_unique)
    except (ValueError, RecursionError) as exc:
        raise ValueError("Повреждён JSON или отсутствует заголовок Zeek TSV.") from exc
    if not isinstance(fields, dict):
        raise ValueError("Ожидался JSON-объект Zeek.")
    _check_json(fields)
    return fields


def _kind(fields: dict, path: str | None) -> str:
    matches = [name for name, keys in _SIGNATURES.items() if not keys.isdisjoint(fields)]
    explicit = path if fields.get("_path") is None else fields["_path"]
    if explicit is not None:
        if not isinstance(explicit, str) or explicit not in _SIGNATURES:
            raise ValueError("Поддерживаются только журналы conn, http и dns.")
        if (path and path != explicit) or (matches and explicit not in matches):
            raise ValueError("Поля записи не соответствуют заявленному типу журнала.")
        return explicit
    if len(matches) == 1:
        return matches[0]
    raise ValueError("По набору полей нельзя однозначно определить тип журнала Zeek.")


def _validate(fields: dict, kind: str):
    required = {"conn": "proto", "http": "method", "dns": "query"}[kind]
    for key in ("ts", "id.orig_h", "id.resp_h", required):
        if fields.get(key) in (None, ""):
            raise ValueError(f"Отсутствует обязательное поле {key}.")
    try:
        parse_zeek_record(fields, kind)
    except ValueError as exc:
        raise ValueError(f"Некорректное поле {str(exc).split()[-1]}.") from exc
    except OverflowError as exc:
        raise ValueError("Слишком большая временная отметка или длительность.") from exc
    try:
        ts = fields["ts"]
        end = ts + (fields.get("duration") or 0)
        window_end = (ts // 60 + 1) * 60
        datetime.fromtimestamp(max(end, window_end), timezone.utc)
    except (OverflowError, OSError, ValueError) as exc:
        raise ValueError("Время события выходит за допустимые границы.") from exc
    for key in ("id.orig_h", "id.resp_h"):
        try:
            ip_address(fields[key])
        except ValueError as exc:
            raise ValueError(f"Некорректный IP-адрес в поле {key}.") from exc
    for key in _COUNTS:
        value = fields.get(key)
        if value is not None and (type(value) is not int or not 0 <= value < 2**64):
            raise ValueError(f"Ожидалось неотрицательное целое число в поле {key}.")
    if fields.get("status_code") is not None and not 100 <= fields["status_code"] <= 599:
        raise ValueError("Код ответа HTTP вне диапазона 100–599.")
    for key in ("uid", "host", "conn_state", "qtype_name", "rcode_name"):
        if fields.get(key) is not None and not isinstance(fields[key], str):
            raise ValueError(f"Ожидалась строка в поле {key}.")
    for key in ("qtype", "rcode"):
        code = fields.get(key)
        if code is not None and not isinstance(code, str) and not (type(code) is int and 0 <= code <= 65535):
            raise ValueError(f"Ожидался строковый или числовой код DNS в поле {key}.")
    answers = fields.get("answers")
    if answers is not None and (not isinstance(answers, list) or not all(isinstance(a, str) for a in answers)):
        raise ValueError("Ожидался список строк в поле answers.")


def _lines(stream: BinaryIO, limit: int):
    if limit <= 0:
        raise ValueError("Ограничение размера записи должно быть положительным.")
    position = line = 0
    while chunk := stream.readline(limit + 2):
        start = position
        line += 1
        position += len(chunk)
        body = chunk.removesuffix(b"\r\n").removesuffix(b"\n")
        if len(chunk) == limit + 2 and not chunk.endswith(b"\n"):
            # Дочитываем одну повреждённую строку, не сохраняя её остаток.
            while part := stream.readline(limit + 2):
                position += len(part)
                if part.endswith(b"\n"):
                    break
        yield line, start, body


def parse(stream: BinaryIO, *, max_record_bytes: int = 262144) -> Iterator[Record]:
    """Номер строки начинается с 1, смещения в байтах и записях — с 0.

    #path выдаёт тип без события (fields и error равны None).
    Смещение записи учитывает повреждённые строки данных, но не заголовки.
    """
    offset = 0
    tsv = None
    for line, start, data in _lines(stream, max_record_bytes):
        payload = data.removeprefix(BOM_UTF8) if line == 1 else data
        if not payload.strip() and len(data) <= max_record_bytes:
            continue
        header = _HEADER.match(payload)
        if header and (tsv is None or payload.startswith(b"#separator ")):
            tsv = _TSV()
        fmt = "JSONL" if payload.lstrip().startswith(b"{") else "unknown"
        if tsv:
            fmt = "TSV"
        try:
            if len(data) > max_record_bytes:
                raise ValueError("Превышен допустимый размер записи.")
            raw = data.decode("utf-8")
            text = raw.removeprefix("\ufeff") if line == 1 else raw
            if header:
                path = tsv.header(text)
                if path:
                    yield Record(path, line, offset, start, format=fmt)
                if text.startswith("#close" + tsv.separator):
                    tsv = None
                continue
            fields = tsv.row(text) if tsv else _json(text)
            kind = _kind(fields, tsv.path if tsv else None)
            _validate(fields, kind)
            yield Record(kind, line, offset, start, raw, fields, format=fmt)
        except ValueError as exc:
            if header:
                tsv.invalid = True
            message = "Нарушена кодировка UTF-8." if isinstance(exc, UnicodeError) else str(exc)
            yield Record("", line, offset, start, error=message, format=fmt)
        if not header:
            offset += 1
