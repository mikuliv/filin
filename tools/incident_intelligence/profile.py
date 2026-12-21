"""Раздельные замеры времени, памяти и контрольных сумм."""

import cProfile
import gc
import sys
import time
import tracemalloc
from hashlib import sha256
from . import build_incident_candidate, verify_evidence, export
from .identity import encode
from .benchmark import sample


def run(n, mode):
    doc = sample(n)
    gc.collect()
    if mode == "memory":
        tracemalloc.start()
    start = time.perf_counter()
    card = build_incident_candidate(doc)
    built = time.perf_counter()
    if verify_evidence(card) != "MISSING_SOURCE":
        raise ValueError("unexpected evidence")
    verified = time.perf_counter()
    raw = encode(card)
    encoded = time.perf_counter()
    html = export(card, "html")
    end = time.perf_counter()
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    print(
        mode,
        n,
        *[
            round(b - a, 5)
            for a, b in zip(
                (start, built, verified, encoded), (built, verified, encoded, end)
            )
        ],
        peak,
        sha256(raw.encode()).hexdigest(),
        sha256(html.encode()).hexdigest(),
        flush=True
    )


if __name__ == "__main__":
    for size in map(int, sys.argv[1:]):
        for phase in ("cold", "warm", "warm", "warm", "memory"):
            run(size, phase)
    cProfile.run("run(1000,'profile')", sort="cumtime")
