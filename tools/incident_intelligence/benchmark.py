"""Single-process synthetic size sweep. Timings include public API validation."""
import time
import tracemalloc
import gc

from . import resolve_entities, reconstruct, build_incident_candidate, verify_evidence, export
from .identity import encode


def sample(n):
    doc = dict(schema_version="case_v1", case_id="scale", as_of="2026-01-01T10:00:00Z",
               entities=[dict(id="session", source="s", type="Session", kind="session",
                              value="local", namespace="test", scope="scale")],
               events=[dict(id=f"e{i:05}", source="s", type="sample", entities=["session"],
                            stream="s", sequence=i, session="session") for i in range(n)])
    return doc


def measure(n):
    doc = sample(n)
    gc.collect()
    tracemalloc.start()
    results = []
    def timed(fn, *args):
        start = time.perf_counter()
        value = fn(*args)
        results.append(round(time.perf_counter()-start, 3))
        return value
    timed(resolve_entities, doc)
    graph = timed(reconstruct, doc)
    count = len(graph["relations"])
    del graph
    card = timed(build_incident_candidate, doc)
    assert timed(verify_evidence, card) == "MISSING_SOURCE"
    timed(encode, card)
    output = timed(export, card, "html")
    print(n, count, *results, round(tracemalloc.get_traced_memory()[1]/1048576, 1), len(output.encode()), flush=True)
    tracemalloc.stop()


if __name__ == "__main__":
    for size in (10, 100, 1000, 10000):
        measure(size)
