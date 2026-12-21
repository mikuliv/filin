"""Последовательный адаптер B47. Не подключается к чужому проекту."""

import os, time, shutil, sys, json, subprocess, hashlib
from pathlib import Path
import psutil, dpkt
from ml.experiments.b1317.audit import ROOT, read, sha, save, OUT
from ml.experiments.campaign_b47 import digest, docker

LAB = Path(__file__).parent
DATA = (ROOT / "captures").resolve()
PROJECT = "filin-b1317"
PAUSE = ROOT / "pause"


def compose(*args):
    return subprocess.run(
        ["docker", "compose", "-p", PROJECT, "-f", str(LAB / "compose.yaml"), *args],
        check=True,
        text=True,
        capture_output=True,
        timeout=90,
        env=dict(os.environ, B1317=DATA.as_posix()),
    ).stdout.strip()


def verify(folder):
    m = read(folder / "receipt.json")
    if m["id"] != folder.name or m["files"] != digest(folder / "raw"):
        raise ValueError("integrity")
    return m


def joins(folder):
    raw = folder / "raw"
    task = read(raw / "task.json")
    logs = {}
    for name in ("conn", "http"):
        lookup = {}
        for i, s in enumerate((raw / (name + ".log")).read_bytes().splitlines()):
            r = json.loads(s)
            key = (r["id.orig_p"], r["id.resp_p"])
            if r["id.resp_h"] != task["host"]:
                raise ValueError("flow")
            lookup.setdefault(key, []).append((i, r))
        for values in lookup.values():
            values.sort(key=lambda t: t[1]["ts"])
        logs[name] = lookup
    with (raw / "traffic.pcap").open("rb") as f:
        packets = list(dpkt.pcap.Reader(f))
    evidence = {}
    for idx, (ts, b) in enumerate(packets):
        ip = dpkt.ethernet.Ethernet(b).data
        tcp = ip.data
        if tcp.dport in (8080, 8081) and tcp.flags & dpkt.tcp.TH_SYN:
            evidence.setdefault((tcp.sport, tcp.dport), []).append((idx, ts))
    prev = 0
    for win in task["windows"]:
        pairs = []
        for src, port, path, status, size in win["records"]:
            key = (src, port)
            c, h = [logs[k][key].pop(0) for k in ("conn", "http")]
            req = h[1]
            pkt = [evidence[key].pop(0)]
            if (
                c[1]["uid"] != req["uid"]
                or req["uri"] != path
                or req["status_code"] != status
                or req["response_body_len"] != size
                or abs(pkt[0][1] - c[1]["ts"]) > 0.00001
                or not prev <= req["ts"] <= packets[-1][0] + 0.00001
            ):
                raise ValueError("alignment")
            prev = req["ts"]
            pairs.append((c, h, pkt[0][0]))
        yield win, pairs
    if any(any(z.values()) for z in logs.values()) or any(evidence.values()):
        raise ValueError("orphan")


def capture(i, ids):
    start = time.monotonic()
    folder = DATA / f"run{i:03}"
    raw = folder / "raw"
    if folder.exists():
        if (
            folder.is_symlink()
            or folder.resolve().parent != DATA
            or (folder / "receipt.json").exists()
        ):
            raise ValueError("unsafe or completed run")
        folder.rename(DATA / (folder.name + "-interrupted-" + str(time.time_ns())))
    raw.mkdir(parents=True)
    path = "/data/" + folder.name + "/raw"

    def run(k, *args):
        return docker("exec", "-w", path, ids[k], *args)

    docker(
        "exec",
        "-d",
        "-w",
        path,
        ids["sensor"],
        "sh",
        "-c",
        "echo $$ > pid; exec tcpdump --immediate-mode -B 8192 -p -i eth0 -s0 -w /tmp/traffic.pcap 'tcp port 8080 or tcp port 8081' 2>sensor.txt",
    )
    time.sleep(0.4)
    t = time.monotonic()
    try:
        task = json.loads(
            docker("exec", ids["client"], "python", "-B", "/traffic.py", str(i))
        )
    finally:
        time.sleep(0.3)
        run("sensor", "sh", "-c", 'kill -INT "$(cat pid)"')
    elapsed = time.monotonic() - t
    save(raw / "task.json", task)
    time.sleep(0.25)
    run("sensor", "cp", "/tmp/traffic.pcap", "traffic.pcap")
    run(
        "zeek",
        "/usr/local/zeek/bin/zeek",
        "-C",
        "-r",
        "traffic.pcap",
        "LogAscii::use_json=T",
    )
    if len(list(joins(folder))) != 20:
        raise ValueError("windows")
    m = dict(
        id=folder.name,
        files=digest(raw),
        seconds=time.monotonic() - start,
        observation=elapsed,
        bytes=sum(p.stat().st_size for p in raw.iterdir()),
        rss=psutil.Process().memory_info().rss,
        protocol=sha(OUT / "protocol.json"),
        instance=ids["server"],
        client=sha(LAB / "traffic.py"),
    )
    save(folder / "receipt.json", m)
    print(i, m["seconds"], m["bytes"], flush=True)


def main(action):
    DATA.mkdir(exist_ok=True)
    if action == "pause":
        PAUSE.touch()
        return
    done = [verify(p.parent) for p in sorted(DATA.glob("run???/receipt.json"))]
    elapsed = sum(x["seconds"] for x in done)
    size = sum(x["bytes"] for x in done)
    print(
        dict(
            groups=len(done),
            seconds=elapsed,
            bytes=size,
            paused=PAUSE.exists(),
            plan=152,
        ),
        flush=True,
    )
    if action in ("plan", "status", "summarize"):
        return
    if action in ("verify", "replay"):
        if len(set(m["files"]["traffic.pcap"] for m in done)) != len(done):
            raise ValueError("duplicate")
        for m in done:
            if len(list(joins(DATA / m["id"]))) != 20:
                raise ValueError("windows")
        return
    if action not in ("pilot", "run", "resume", "preflight", "dry-run"):
        raise ValueError(action)
    if action == "resume":
        PAUSE.unlink(missing_ok=True)
    if action == "run" and len(done) < 2:
        raise ValueError("pilot")
    if docker(
        "ps", "-aq", "--filter", "label=com.docker.compose.project=" + PROJECT
    ) or docker(
        "network", "ls", "-q", "--filter", "label=com.docker.compose.project=" + PROJECT
    ):
        raise ValueError("project exists")
    compose("config", "-q")
    expected = {
        "generator": "4a912c77a6b701ccf75ce1e9a0a6610d4292d95ba1fc9657bee13f6b342c5ae0",
        "sensor": "7653a1a4f32ee5d9cd94d98237514939f7c58018bd10b767a1839162e4a59264",
        "zeek": "75d27373db31f016a6d07687457b1ce7262eb71e855df59cfc9a9f6ad1c9ace6",
    }
    for role, h in expected.items():
        if (
            docker(
                "image",
                "inspect",
                "--format",
                "{{.Id}}",
                "filin-vnext-dev/" + role + ":latest",
            )
            != "sha256:" + h
        ):
            raise ValueError("image changed")
    if (
        shutil.disk_usage(DATA).free < 26e9
        or min(psutil.virtual_memory().total / 2, psutil.virtual_memory().available)
        < 3e9
        or elapsed > 43100
    ):
        raise ValueError("budget")
    if action in ("preflight", "dry-run") or len(done) >= (
        2 if action == "pilot" else 152
    ):
        return
    t = time.monotonic()
    try:
        compose("up", "-d", "--pull", "never")
        ids = {
            k: compose("ps", "-q", k) for k in ("sensor", "zeek", "client", "server")
        }
        print("startup", time.monotonic() - t, flush=True)
        for i in range(2 if action == "pilot" else 152):
            if (DATA / f"run{i:03}" / "receipt.json").exists():
                continue
            if (
                PAUSE.exists()
                or elapsed + time.monotonic() - t > 43100
                or size > 29e9
                or shutil.disk_usage(DATA).free < 26e9
                or min(
                    psutil.virtual_memory().total / 2, psutil.virtual_memory().available
                )
                < 3e9
            ):
                break
            capture(i, ids)
            size += read(DATA / f"run{i:03}" / "receipt.json")["bytes"]
        print(
            docker(
                "stats",
                "--no-stream",
                "--format",
                "{{.Name}} {{.MemUsage}} {{.CPUPerc}}",
                *ids.values(),
            )
        )
    except subprocess.CalledProcessError as e:
        print(e.stderr)
        raise
    finally:
        compose("down", "--timeout", "3")


if __name__ == "__main__":
    action = sys.argv[1]
    if action in ("pilot", "run", "resume"):
        import msvcrt

        with (ROOT / "campaign.lock").open("a+b") as guard:
            guard.seek(0)
            msvcrt.locking(guard.fileno(), msvcrt.LK_NBLCK, 1)
            main(action)
    else:
        main(action)
