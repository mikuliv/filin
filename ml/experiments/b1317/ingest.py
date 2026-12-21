"""Ограниченный импорт в локальный реестр. Архивы не распаковываются."""

import argparse, csv, io, ipaddress, json, math, re, time, os
from datetime import datetime
import dpkt
from tools.vnext.telemetry import (
    validate_normalized_event,
    assert_no_ground_truth_leakage,
)
from .audit import ROOT, sha, read, save

BASE = ROOT / "inbox"
FIELDS = "StartTime Dur Proto SrcAddr Sport Dir DstAddr Dport State sTos dTos TotPkts TotBytes SrcBytes Label".split()
ZE = "ts uid id.orig_h id.orig_p id.resp_h id.resp_p proto".split()
UNITS = {
    "ctu": "local+s",
    "zeek-json": "epoch_s",
    "zeek-tsv": "epoch_s",
    "pcap": "packet_s",
    "pcapng": "packet_s",
    "json": "iso8601",
    "jsonl": "iso8601",
}


def safe(base, name):
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,80}", name) or name.endswith("."):
        raise ValueError("filename")
    p = base / name
    if (
        not p.resolve().is_relative_to(ROOT.resolve())
        or p.resolve().parent != ROOT.resolve() / base.name
        or p.is_symlink()
        or p.resolve().is_reserved()
    ):
        raise ValueError("path")
    return p


def number(v, cap=1e15, integer=False):
    if isinstance(v, bool):
        raise ValueError("boolean")
    x = float(v)
    if not 0 <= x <= cap or (integer and not x.is_integer()):
        raise ValueError("range")
    return int(x) if integer else x


def strict(v):
    if isinstance(v, dict):
        for x in v.values():
            strict(x)
    elif isinstance(v, list):
        for x in v:
            strict(x)
    elif isinstance(v, float) and not math.isfinite(v):
        raise ValueError("nonfinite")


def stamp(x):
    if not 631152000 <= number(x) <= 4102444800:
        raise ValueError("time")
    return float(x)


def parse(raw, fmt):
    if fmt not in UNITS or raw.startswith((b"PK\x03\x04", b"\x1f\x8b")):
        raise ValueError("unsupported format")
    if fmt in ("pcap", "pcapng"):
        cls = dpkt.pcap.Reader if fmt == "pcap" else dpkt.pcapng.Reader
        f = io.BytesIO(raw)
        if fmt == "pcapng":
            import struct

            endian = "<" if raw[8:12] == bytes.fromhex("4d3c2b1a") else ">"
            pos = 0
            while pos < len(raw):
                kind, size = struct.unpack_from(endian + "II", raw, pos)
                if (
                    size < 12
                    or size % 4
                    or pos + size > len(raw)
                    or struct.unpack_from(endian + "I", raw, pos + size - 4)[0] != size
                ):
                    raise ValueError("block")
                if kind not in (0x0A0D0D0A, 1, 6) or (
                    kind == 6
                    and (
                        size < 32
                        or struct.unpack_from(endian + "I", raw, pos + 8)[0]
                        or struct.unpack_from(endian + "I", raw, pos + 20)[0]
                        > size - 32
                    )
                ):
                    raise ValueError("unsupported block")
                pos += size
        else:
            import struct

            endian = (
                "<"
                if raw[:4] in (bytes.fromhex("d4c3b2a1"), bytes.fromhex("4d3cb2a1"))
                else ">"
            )
            pos = 24
            while pos < len(raw):
                if pos + 16 > len(raw):
                    raise ValueError("packet header")
                size, wire = struct.unpack_from(endian + "II", raw, pos + 8)
                if size > wire or pos + 16 + size > len(raw):
                    raise ValueError("truncation")
                pos += 16 + size
        reader = cls(f)
        if reader.datalink() != 1:
            raise ValueError("ethernet only")
        for ts, buf in reader:
            if len(buf) < 14:
                raise ValueError("frame")
            yield dict(time=stamp(ts), captured_bytes=len(buf))
        return
    lines = raw.decode("utf-8-sig").splitlines()
    if any(len(s) > 65536 for s in lines):
        raise ValueError("line")
    if fmt == "ctu":
        rd = csv.DictReader(lines, strict=True)
        if rd.fieldnames != FIELDS:
            raise ValueError("Argus schema")
        for r in rd:
            if None in r or None in r.values():
                raise ValueError("columns")
            dt = datetime.strptime(r["StartTime"], "%Y/%m/%d %H:%M:%S.%f")
            if not 1990 <= dt.year < 2100:
                raise ValueError("date")
            if r["Proto"] not in ("tcp", "udp", "icmp"):
                yield dict(excluded="protocol")
                continue
            if r["Proto"] in ("tcp", "udp"):
                for key in ("Sport", "Dport"):
                    number(r[key], 65535, True)
            addr = [str(ipaddress.ip_address(r[k])) for k in ("SrcAddr", "DstAddr")]
            label = r["Label"]
            tag = next(
                (
                    x
                    for x in ("Botnet", "Normal", "Background")
                    if x in label.split("-")
                ),
                None,
            )
            if label.startswith("flow=Background"):
                tag = "Background"
            if not tag:
                raise ValueError("category")
            yield dict(
                local=dt.isoformat(),
                duration_s=number(r["Dur"], 31536000),
                hosts=addr,
                proto=r["Proto"],
                packets=number(r["TotPkts"], integer=True),
                total_bytes=number(r["TotBytes"], integer=True),
                source_bytes=number(r["SrcBytes"], integer=True),
                annotation=tag if tag != "Background" else None,
            )
        return
    if fmt == "zeek-tsv":
        headers = [s for s in lines if s.startswith("#fields\t")]
        if len(headers) != 1:
            raise ValueError("TSV header")
        header = headers[0].split("\t")[1:]
        if len(set(header)) != len(header):
            raise ValueError("fields")
        data = (
            dict(zip(header, s.split("\t"), strict=True))
            for s in lines
            if not s.startswith("#")
        )
    elif fmt == "json":
        obj = json.loads(raw)
        data = obj if isinstance(obj, list) else [obj]
    else:
        data = map(json.loads, lines)
    for r in data:
        strict(r)
        if not isinstance(r, dict):
            raise ValueError("object")
        assert_no_ground_truth_leakage(r)
        if fmt.startswith("zeek"):
            if (
                not set(ZE) <= r.keys()
                or r["proto"] not in ("tcp", "udp")
                or not re.fullmatch("[A-Za-z0-9]{1,64}", r["uid"])
            ):
                raise ValueError("Zeek schema")
            yield dict(
                time=stamp(r["ts"]),
                uid=r["uid"],
                hosts=[str(ipaddress.ip_address(r[k])) for k in ZE[2:6:2]],
                ports=[number(r[k], 65535, True) for k in ZE[3:6:2]],
                proto=r["proto"],
            )
        else:
            validate_normalized_event(r)
            dt = datetime.fromisoformat(r["temporal"]["event_timestamp"])
            if not dt.tzinfo:
                raise ValueError("timezone")
            stamp(dt.timestamp())
            yield r


def process(meta):
    start = time.monotonic()
    path = safe(BASE, meta["file"])
    fmt = meta["format"]
    if meta["units"] != UNITS[fmt] or not all(
        meta.get(k)
        for k in (
            "version",
            "origin",
            "license",
            "id",
            "labels",
            "trust",
            "limitations",
        )
    ):
        raise ValueError("metadata")
    safe(BASE, meta["id"])
    if not path.is_file() or path.stat().st_size > 4 * 1024**2:
        raise ValueError("size")
    raw = path.read_bytes()
    import hashlib

    if hashlib.sha256(raw).hexdigest() != meta["sha256"]:
        raise ValueError("digest")
    seen = set()
    data = []
    for i, r in enumerate(parse(raw, fmt)):
        if i >= 25000 or time.monotonic() - start > 15:
            raise ValueError("budget")
        key = r.get("event_id", r.get("uid", json.dumps(r, sort_keys=True)))
        if key in seen and "excluded" not in r and fmt not in ("pcap", "pcapng"):
            raise ValueError("duplicate")
        seen.add(key)
        data.append(dict(offset=i, value=r))
    if not data:
        raise ValueError("empty")
    good = [x["value"] for x in data if "excluded" not in x["value"]]
    if not good:
        raise ValueError("unsupported")
    quality = dict(
        n=len(data),
        usable=len(good),
        unknown=(
            sum(x.get("annotation") is None for x in good) if fmt == "ctu" else None
        ),
        fields=sorted(good[0]),
        compatibility="EXACT" if fmt in ("json", "jsonl") else "PARTIALLY_COMPATIBLE",
        scope="events" if fmt in ("json", "jsonl") else "source statistics",
    )
    return dict(source=meta, quality=quality, records=data)


def main():
    cli = argparse.ArgumentParser()
    cli.add_argument(
        "action",
        choices="inspect validate register import normalize compatibility quality verify summarize".split(),
    )
    cli.add_argument("manifest")
    cli.add_argument("--dry-run", action="store_true")
    args = cli.parse_args()
    file = safe(BASE, args.manifest)
    if file.stat().st_size > 16384:
        raise ValueError("manifest")
    result = process(read(file))
    meta = result["source"]
    reg = ROOT / "registry"
    dest = safe(reg, meta["id"] + ".json")
    src = safe(reg, meta["id"] + ".source.json")
    if args.action == "verify" and (read(src) != meta or read(dest) != result):
        raise ValueError("replay")
    if args.action in ("register", "import", "normalize") and not args.dry_run:
        reg.mkdir(exist_ok=True)
        for p, v in [(src, meta)] + (
            [] if args.action == "register" else [(dest, result)]
        ):
            if p.exists():
                if read(p) != v:
                    raise ValueError("immutable")
            else:
                save(p, v)
    print(json.dumps({k: v for k, v in result.items() if k != "records"}))


if __name__ == "__main__":
    main()
