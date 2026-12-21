"""Изолированная кампания B4. Один запуск стенда — один кластер."""
import argparse
import itertools
import json
import os
import platform
import random
import shutil
import subprocess
import time
import uuid
from collections import Counter
from pathlib import Path

import psutil
from threadpoolctl import threadpool_limits

from ml.experiments.normal_http_b import b, lab

ROOT = lab.ROOT / ".filin-engineering/b47"
PROTOCOL = lab.ROOT / "docs/research/detection-b47-protocol.json"
SPEC = b.read(PROTOCOL)
LIMIT = SPEC["budget"]
LOCK = lab.ROOT / "docs/research/detection-b47-lock.json"
PHASES = ("pilot", "training", "validation", "calibration", "holdout")
ROUTES = {
    "navigate": ["/", "/docs", "/api/items", "/status"],
    "health": ["/status"], "poll": ["/api/items"], "pulse": ["/api/pulse"],
    "read": ["/docs", "/docs", "/"], "dashboard": ["/status", "/api/pulse"],
    "retry": ["/outdated", "/docs", "/docs"], "stale": ["/old", "/"],
    "sync": ["/api/items", "/api/items", "/api/pulse"],
    "refresh": ["/", "/", "/status"], "mixed": ["/docs", "/missing", "/api/items", "/"],
    "recovery": ["/missing", "/missing", "/status", "/docs"],
    "upgrade": ["/version-old", "/docs", "/api/pulse", "/api/items"],
    "batch": ["/api/items", "/api/items", "/api/items", "/status"],
}
CLIENT = """
import concurrent.futures, http.client, json, sys, time
tasks = json.loads(sys.argv[1])
def visit(task):
    paths, pause, reuse = task
    client = http.client.HTTPConnection("target-http",8080,timeout=3)
    for i, url in enumerate(paths):
        if i:
            time.sleep(pause/1000)
        client.request("GET", url)
        response = client.getresponse()
        response.read()
        if response.status not in (200,404):
            raise RuntimeError(response.status)
        if not reuse:
            client.close()
    client.close()
with concurrent.futures.ThreadPoolExecutor(3) as pool:
    list(pool.map(visit,tasks))
"""


def plan(phase):
    offset = sum(SPEC["splits"][p] for p in PHASES[:PHASES.index(phase)])
    for i in range(SPEC["splits"][phase]):
        rng = random.Random(SPEC["seed"] + offset + i)
        f = SPEC["factors"]
        env = (i + {"calibration": 2}.get(phase, 0)) % 4
        profile = ("navigate", "poll", "health")[i // 4 % 3]
        cells = [[profile, n, d, r] for n, d, r in itertools.product(f["count"], f["pause_ms"], f["reuse"])]
        for j in range(4):
            k = i*4+j
            name = list(ROUTES)[3 + k % 9]
            if phase == "holdout" and j == 3:
                name = ("upgrade", "batch")[i % 2]
            cells.append([name, rng.choice([5, 7, 9]), f["extra_pause_ms"][k % 5], bool(rng.randrange(2))])
        rng.shuffle(cells)
        yield dict(id=f"{phase}-{i:02}", phase=phase, env=env, cells=cells)


def tasks(cell, env):
    profile, n, delay, reuse = cell
    paths = (ROUTES[profile]*n)[:n]
    clients = 1 + env % 2
    jobs = [[paths[i::clients], delay, reuse] for i in range(clients)]
    if env >= 2:
        jobs.append([["/api/pulse"]*3, 30, True])
    return jobs


def docker(*args):
    return subprocess.run(["docker", *args], capture_output=True, text=True,
                          timeout=45, check=True).stdout.strip()


def preflight():
    if not lab.docker_available()[0]:
        raise RuntimeError("Docker unavailable")
    if set(lab.CONTAINERS.values()) & set(docker("ps", "-a", "--format", "{{.Names}}").splitlines()):
        raise RuntimeError("occupied containers")
    if lab.NETWORK in docker("network", "ls", "--format", "{{.Name}}").splitlines():
        raise RuntimeError("occupied network")
    if "filin-vnext-lab" in docker("ps", "-a", "--filter", "label=com.docker.compose.project=filin-vnext-lab",
                                   "--format", "{{.Label \"com.docker.compose.project\"}}"):
        raise RuntimeError("occupied project")
    return dict(images=lab._image_ids(), engine=docker("version", "--format", "{{.Server.Version}}"),
                python=platform.python_version(), numpy=b.np.__version__, sklearn=b.sklearn.__version__,
                cpu=psutil.cpu_count(), free=shutil.disk_usage(ROOT.parent).free, ram=psutil.virtual_memory().available)


def limits(seconds, size, free, ram):
    if (seconds >= LIMIT["seconds"] - 60 or size + 32_000_000 > LIMIT["bytes"]
            or free < LIMIT["reserve"] + 32_000_000 or ram * LIMIT["ram_fraction"] < 2_000_000_000):
        raise RuntimeError("campaign resource limit")


def digest(path):
    return {f.relative_to(path).as_posix(): b.sha(f) for f in sorted(path.rglob("*")) if f.is_file()}


def extract(path, events, obs):
    b.validate_observation_bundle(obs, events=events)
    env, _ = lab.SessionFeatureAdapter().extract_window(path / "zeek", path.name, 0, window_duration_seconds=1.0)
    return lab.build_feature_bundle(obs, events, legacy_values=list(env["features"].values()),
                                    interaction_graph=lab.build_interaction_graph([obs], [events]))


def zeek(path):
    folder = path.relative_to(lab.ARTIFACT_ROOT).as_posix()
    docker("exec", "-w", "/artifacts/"+folder+"/zeek", lab.CONTAINERS["zeek"],
           "/usr/local/zeek/bin/zeek", "-C", "-r", "../capture/traffic.pcap", "LogAscii::use_json=T")


def capture(path, jobs, meta):
    for sub in ("capture", "zeek"):
        (path/sub).mkdir(parents=True)
    b.save(path/"generator-result.json", {"target_capabilities": meta["target"]})
    cap = lab._capture(["docker", "exec", lab.CONTAINERS["generator"], "python", "-c",
                        CLIENT, json.dumps(jobs)], path/"capture/traffic.pcap")
    if not cap["closed"]:
        raise ValueError("incomplete capture")
    zeek(path)
    events, obs, _ = lab.normalize(path, *meta["ips"], False)
    http = [e["payload"] for e in events if e["event_type"] == "http.request"]
    expected = Counter(p for paths, _, _ in jobs for p in paths)
    if (Counter(h["path"] for h in http) != expected
            or sum(e["event_type"] == "network.flow" for e in events) != sum(1 if r else len(p) for p, _, r in jobs)
            or any(h["status_code"] != (404 if h["path"] in ("/old", "/outdated", "/missing", "/version-old")
                                        else 200) for h in http)):
        raise ValueError("HTTP mismatch")
    bundle = extract(path, events, obs)
    for name, value in (("capture", cap), ("events", events), ("observation", obs), ("features", bundle)):
        b.save(path/(name+".json"), value)


def verify_group(folder, item, replay=False):
    record = b.read(folder/"complete.json")
    path = folder / record["attempt"]
    if (path.parent != folder or record["plan"] != item or record["files"] != digest(path)
            or record["protocol"] != b.sha(PROTOCOL)):
        raise ValueError("damaged cluster " + item["id"])
    if replay:
        for i in range(len(item["cells"])):
            case = path / str(i)
            events = b.read(case/"events.json")
            obs = b.read(case/"observation.json")
            if extract(case, events, obs) != b.read(case/"features.json"):
                raise ValueError("replay mismatch")
            for event in events:
                raw = event["provenance"]["raw_evidence"]
                log = case/"zeek"/Path(raw["locator"]).name
                row = lab.parse_zeek_log(log)[raw["record_offset"]]
                if (b.sha(log) != raw["sha256"] or b.canonical_digest(row) !=
                        event["provenance"]["transformation_chain"][0]["output_digest"]):
                    raise ValueError("source mismatch")
    return path


def usage():
    return sum(f.stat().st_size for f in ROOT.rglob("*") if f.is_file())


def elapsed():
    return sum(b.read(p)["seconds"] for p in ROOT.glob("*-*/time-*.json"))


def execute(item, deadline):
    folder = ROOT/item["id"]
    folder.mkdir(exist_ok=True)
    if (folder/"complete.json").exists():
        verify_group(folder, item)
        return
    info = preflight()
    attempt = uuid.uuid4().hex
    path = folder/attempt
    (path/"target").mkdir(parents=True)
    old = lab.ARTIFACT_ROOT
    lab.ARTIFACT_ROOT = path
    start = time.monotonic()
    stamp = folder/("time-"+attempt+".json")
    state = dict(start=lab.utc_now(), seconds=0, completed=0, status="started")
    b.save(stamp, state)
    try:
        try:
            lab.compose("up", "--no-build", "--pull", "never", "-d")
            if docker("network", "inspect", lab.NETWORK, "--format", "{{.Internal}}") != "true":
                raise RuntimeError("network not internal")
            for name in lab.CONTAINERS.values():
                if docker("inspect", "-f", "{{.HostConfig.Privileged}}", name) != "false":
                    raise RuntimeError("privileged")
            target = docker("inspect", "-f", "{{.Id}}", lab.CONTAINERS["target-http"])
            meta = dict(info=info, revision=lab.command(["git", "rev-parse", "HEAD"], capture=True).strip(),
                        target=dict(target_id="vnext-docker-target-http", network_scope="docker_internal",
                                    instance_id=target, http_port=8080, host="target-http"),
                        ips=[lab._container_ip(lab.CONTAINERS[k]) for k in ("generator", "target-http")])
            b.save(path/"metadata.json", meta)
            for i, cell in enumerate(item["cells"]):
                limits(LIMIT["seconds"] + time.monotonic()-deadline, usage(),
                       shutil.disk_usage(path).free, psutil.virtual_memory().available)
                capture(path/str(i), tasks(cell, item["env"]), meta)
                state.update(seconds=time.monotonic()-start, completed=i+1,
                             rss=psutil.Process().memory_info().rss)
                b.save(stamp, state)
        finally:
            lab.compose("down", "--timeout", "1")
        b.save(folder/"complete.json", dict(plan=item, attempt=attempt, files=digest(path),
                                             protocol=b.sha(PROTOCOL)))
        state["status"] = "complete"
    except BaseException as exc:
        state.update(status="interrupted", error=repr(exc)[:1000])
        raise
    finally:
        lab.ARTIFACT_ROOT = old
        state.update(seconds=time.monotonic()-start, end=lab.utc_now())
        b.save(stamp, state)

def status(phase, verify=False, replay=False):
    items = list(plan(phase))
    done = 0
    for item in items:
        folder = ROOT/item["id"]
        if (folder/"complete.json").exists():
            if verify:
                verify_group(folder, item, replay)
            done += 1
    pilot = ROOT/"pilot-00"
    cost = sum(b.read(p)["seconds"] for p in pilot.glob("time-*.json")) or 90
    size = sum(f.stat().st_size for f in pilot.rglob("*") if f.is_file()) or 8_000_000
    return dict(phase=phase, groups=len(items), complete=done, windows=done*12,
                estimate_seconds=cost*(len(items)-done), estimate_bytes=size*(len(items)-done))


def run(phases, seconds, count):
    ROOT.mkdir(exist_ok=True, parents=True)
    guard = ROOT/"active"
    guard.mkdir()
    try:
        remaining = min(seconds, LIMIT["seconds"]-elapsed())
        deadline = time.monotonic()+remaining
        for phase in phases:
            if phase == "holdout":
                lock = b.read(LOCK)
                if (lock["protocol"] != b.sha(PROTOCOL) or
                        subprocess.check_output(["git", "show", "HEAD:"+LOCK.relative_to(lab.ROOT).as_posix()])
                        != LOCK.read_bytes().replace(b"\r\n", b"\n")):
                    raise ValueError("uncommitted freeze")
            for item in plan(phase):
                if (ROOT/item["id"]/"complete.json").exists():
                    verify_group(ROOT/item["id"], item)
                    continue
                if count <= 0 or deadline-time.monotonic() <= 60:
                    return
                limits(LIMIT["seconds"]+time.monotonic()-deadline, usage(),
                       shutil.disk_usage(ROOT).free, psutil.virtual_memory().available)
                execute(item, deadline)
                count -= 1
                print(item["id"], round(elapsed(), 1), flush=True)
    finally:
        guard.rmdir()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["plan", "preflight", "run", "resume", "status",
                                           "verify", "replay", "summarize"])
    parser.add_argument("phase", choices=(*PHASES, "main", "all"))
    parser.add_argument("--seconds", type=int, default=21600)
    parser.add_argument("--groups", type=int, default=25)
    args = parser.parse_args()
    phases = {"main": PHASES[1:4], "all": PHASES}.get(args.phase, [args.phase])
    if args.action == "preflight":
        print(preflight())
    if args.action == "plan":
        print(json.dumps([item for p in phases for item in plan(p)]))
    if args.action in ("run", "resume"):
        if args.phase == "all":
            parser.error("separate pilot, main and holdout")
        run(phases, args.seconds, args.groups)
    print([status(p, args.action in ("verify", "replay"), args.action == "replay") for p in phases])
    print("seconds", elapsed(), "bytes", usage())


if __name__ == "__main__":
    with threadpool_limits(limits=1):
        main()
