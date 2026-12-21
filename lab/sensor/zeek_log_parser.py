from __future__ import annotations

import json
from pathlib import Path


def parse_zeek_log(path: Path) -> list[dict]:
    """record_offset indexes parsed records. Diagnostics use physical lines starting at one."""
    records = []
    fields = None
    with path.open(encoding="utf-8") as stream:
        for number, line in enumerate(stream, 1):
            if not line.strip():
                continue
            if line.startswith("#") and (fields is not None or not records):
                if line.startswith("#fields\t"):
                    fields = line.rstrip("\n").split("\t")[1:]
                    if not all(fields) or len(set(fields)) != len(fields):
                        raise ValueError(f"{path.name} line {number}: invalid fields")
                elif path.suffix == ".jsonl":
                    raise ValueError(f"{path.name} line {number}: expected JSON")
                continue
            if fields is None:
                try:
                    record = json.loads(line)
                except json.JSONDecodeError as exc:
                    raise ValueError(f"{path.name} line {number}: invalid JSON") from exc
                if not isinstance(record, dict):
                    raise ValueError(f"{path.name} line {number}: expected object")
            else:
                values = line.rstrip("\n").split("\t")
                if len(values) != len(fields):
                    raise ValueError(f"{path.name} line {number}: field count mismatch")
                record = dict(zip(fields, values, strict=True))
            records.append(record)
    return records
