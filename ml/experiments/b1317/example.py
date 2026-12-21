"""Подготовить открытый префикс CTU или представления локального пилота."""

import io, json, sys, hashlib
import dpkt
from .ingest import BASE, UNITS, process
from .audit import ROOT, OUT, save, read

URL = "https://mcfp.felk.cvut.cz/publicDatasets/CTU-Malware-Capture-Botnet-48/detailed-bidirectional-flow-labels/capture20110816-2.binetflow"
HASH = "981b9362e51c54e512c1f240af995f0e2c0fdd1f3c39d85e47d35719c2440834"


def put(name, fmt, raw, **meta):
    path = BASE / name
    if not path.exists():
        path.write_bytes(raw)
    d = dict(
        file=name,
        format=fmt,
        units=UNITS[fmt],
        sha256=hashlib.sha256(raw).hexdigest(),
        **meta
    )
    manifest = BASE / (name.split(".")[0] + ".json")
    if manifest.exists() and read(manifest) != d:
        raise ValueError("metadata")
    result = process(d)
    if not manifest.exists():
        save(manifest, d)
    print(name, result["quality"])
    return result["records"]


def ctu():
    p = BASE / "ctu.csv"
    if p.exists():
        raw = p.read_bytes()
    else:
        from urllib.request import urlopen

        with urlopen(URL, timeout=15) as f:
            if f.url != URL:
                raise ValueError("redirect")
            raw = f.read(262144).rsplit(b"\n", 1)[0] + b"\n"
    if hashlib.sha256(raw).hexdigest() != HASH:
        raise ValueError("CTU prefix")
    put(
        "ctu.csv",
        "ctu",
        raw,
        id="ctu48",
        origin=URL,
        version="2011-prefix262144",
        license="CC-BY CTU Stratosphere",
        labels="Argus flow",
        trust="source only",
        limitations="prefix, no windows",
    )


def pilot():
    folder = ROOT / "captures/run000/raw"

    def local(fmt, raw):
        return put(
            "pilot-" + fmt + ".data",
            fmt,
            raw,
            id="pilot-" + fmt,
            origin="run000",
            version="1",
            license="internal",
            labels="none",
            trust="local",
            limitations="format check only",
        )

    raw = (folder / "traffic.pcap").read_bytes()
    buf = io.BytesIO()
    writer = dpkt.pcapng.Writer(buf)
    for ts, b in dpkt.pcap.Reader(io.BytesIO(raw)):
        writer.writepkt(b, ts=ts)
    if local("pcap", raw) != local("pcapng", buf.getvalue()):
        raise ValueError("frames")
    conn = (folder / "conn.log").read_bytes()
    from .ingest import ZE

    tsv = ["#fields\t" + "\t".join(ZE)] + [
        "\t".join(str(json.loads(s)[k]) for k in ZE) for s in conn.splitlines()
    ]
    if local("zeek-json", conn) != local("zeek-tsv", "\n".join(tsv).encode()):
        raise ValueError("connections")
    events = read(ROOT / "observations/run000.json")[0]["events"]
    if local("json", json.dumps(events).encode()) != local(
        "jsonl", "\n".join(map(json.dumps, events)).encode()
    ):
        raise ValueError("events")


if __name__ == "__main__":
    BASE.mkdir(exist_ok=True)
    {"ctu": ctu, "pilot": pilot}[sys.argv[1]]()
