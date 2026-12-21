from __future__ import annotations

import math
from typing import Any


def parse_zeek_record(record: dict[str, Any], log_type: str) -> dict[str, Any]:
    """Преобразует запись Zeek в единый словарь нормализованного события."""
    if log_type not in {"conn", "dns", "http", "ssh"}:
        raise ValueError("unknown Zeek log_type")
    if not isinstance(record, dict):
        raise ValueError("Zeek object required")
    for key in ("id.orig_h", "id.resp_h", "proto", "service", "query", "method", "uri"):
        if record.get(key) is not None and not isinstance(record[key], str):
            raise ValueError(f"invalid {key}")
    if record.get("auth_success") is not None and type(record["auth_success"]) is not bool:
        raise ValueError("invalid auth_success")
    for key in ("id.orig_p", "id.resp_p", "orig_bytes", "resp_bytes", "status_code"):
        value = record.get(key)
        if value is not None and (type(value) is not int or value < 0 or (key.endswith("_p") and value > 65535)):
            raise ValueError(f"invalid {key}")
    for key in ("ts", "duration"):
        value = record.get(key)
        if value is not None and (type(value) not in (int, float) or not math.isfinite(value) or value < 0):
            raise ValueError(f"invalid {key}")
    return {
        "timestamp": record.get("ts"),
        "event_source": "zeek",
        "log_type": log_type,
        "source_ip": record.get("id.orig_h"),
        "source_port": record.get("id.orig_p"),
        "destination_ip": record.get("id.resp_h"),
        "destination_port": record.get("id.resp_p"),
        "protocol": record.get("proto"),
        "service": record.get("service"),
        "duration": record.get("duration"),
        "bytes_in": record.get("resp_bytes"),
        "bytes_out": record.get("orig_bytes"),
        "raw": record.copy(),
    }


def parse_conn(record: dict[str, Any]) -> dict[str, Any]:
    return parse_zeek_record(record, "conn")


def parse_dns(record: dict[str, Any]) -> dict[str, Any]:
    event = parse_zeek_record(record, "dns")
    event["query"] = record.get("query")
    return event


def parse_http(record: dict[str, Any]) -> dict[str, Any]:
    event = parse_zeek_record(record, "http")
    event["method"] = record.get("method")
    event["uri"] = record.get("uri")
    event["status_code"] = record.get("status_code")
    return event


def parse_ssh(record: dict[str, Any]) -> dict[str, Any]:
    event = parse_zeek_record(record, "ssh")
    event["auth_success"] = record.get("auth_success")
    return event
