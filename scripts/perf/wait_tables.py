"""Print trace summaries. All phase times are wall milliseconds per completed request."""

import json
import sys
from collections import Counter
from pathlib import Path

from terminal_poll import percentiles


def concurrent_wait_ms(waits):
    """Wall time in the union of waits, even when workers overlap."""
    last = total = 0.0
    for start, end in sorted(waits):
        total += max(0.0, end - max(last, start))
        last = max(last, end)
    return total * 1000


def describe_live(trace):
    requests = trace["rows"]
    sockets = trace.get("websockets", [])
    print("WS sessions", len(sockets), "incomplete", sum(r.get("complete") is False for r in sockets),
          "close codes", dict(Counter(
        code for r in sockets for event, _, code in r["events"]
        if event in ("websocket.close", "websocket.disconnect")
    )))
    print("workload failure", trace.get("failure"))
    for scope in ("viewstore", "all instrumented"):
        waits = [
            [(start, end) for name, _, start, end, _ in row.get("lock_waits", [])
             if scope != "viewstore" or name in {"view", "source"}]
            for row in requests
        ]
        print(scope, "max single wait ms",
              round(max((1000 * (end - start) for r in waits for start, end in r), default=0), 2),
              "max request wait ms", round(max(map(concurrent_wait_ms, waits), default=0), 2),
              "requests over 300 ms", sum(concurrent_wait_ms(r) > 300 for r in waits))
    print("max condition wait / pool queue / pin catalog / event-loop lag ms",
          [round(max((r.get(k, 0) for r in requests), default=0), 2)
           for k in ("build_condition.wait", "queue", "pin_catalog")] + [round(max(trace["lags"], default=0), 2)])
    collections: dict[int, list[float]] = {}
    for start, end, generation in trace.get("gc_pauses", []):
        collections.setdefault(generation, []).append(1000 * (end - start))
    for generation, pauses in sorted(collections.items()):
        print("GC generation", generation, "collections", len(pauses), "max pause ms", round(max(pauses), 2))
    for method, route in sorted({(r["method"], r["path"]) for r in requests}):
        rows = [r["ms"] for r in requests
                if r["method"] == method and r["path"] == route and r.get("complete") is True]
        if rows:
            print(method, route, len(rows), "p95 / max ms", percentiles(rows)[1], round(max(rows), 2))


def describe(path):
    d = json.loads(path.read_text())
    rows = [r for r in d["rows"] if r.get("complete") is True]
    print(
        path.stem,
        "requests",
        len(rows),
        "incomplete",
        sum(r.get("complete") is False for r in d["rows"]),
        "completion unknown (legacy)",
        sum("complete" not in r for r in d["rows"]),
        "statuses",
        dict(Counter(r["status"] for r in rows)),
        "builds",
        len(d["builds"]),
        "mtime changes",
        sum(old != new for _, _, old, new in d["builds"]),
        "build seconds",
        round(sum(v for _, v, _, _ in d["builds"]), 2),
        "loop lag p50/95/99",
        percentiles(d["lags"]),
        "peak borrowed at submit",
        max((r.get("borrowed", 0) for r in rows), default=None),
    )
    if "counts" in d:
        describe_live(d)
    for route, query in [
        ("tasks", "project=bench&limit=3000"),
        ("snapshot", ""),
        ("sessions", "project=bench"),
        ("terminal/sessions", ""),
        ("tasks/mentions/summary", None),
        ("tasks/links", None),
    ]:
        requests = [
            r
            for r in rows
            if r["path"] == "/api/" + route and (query is None or r["query"] == query)
        ]
        if not requests:
            continue
        sums = Counter()
        for r in requests:
            sums.update({k: v for k, v in r.items() if isinstance(v, (float, int))})
        print(
            route,
            len(requests),
            "p50/95",
            percentiles([r["ms"] for r in requests])[:2],
            "means",
            {
                k: round(sums[k] / len(requests), 1)
                for k in (
                    "ms",
                    "queue",
                    "view.wait",
                    "view.hold",
                    "worker",
                    "json",
                    "serialize",
                    "rebuild",
                )
            },
            "other waits",
            [
                (k, round(v / len(requests), 2))
                for k, v in sums.most_common()
                if k.endswith(".wait") and k != "view.wait" and v / len(requests) > 1
            ],
        )
    locks = Counter(d["background"])
    for r in rows:
        locks.update(
            {k: v for k, v in r.items() if k.endswith((".wait", ".count", ".hold"))}
        )
    print(
        "lock sums",
        [(k, round(v, 1)) for k, v in locks.most_common() if k.endswith(".wait")][:12],
    )
    print("counts", [(k, int(v)) for k, v in locks.items() if k.endswith(".count")])
    stacks = Counter()
    for s, count in d["stacks"].items():
        if "wait_probe.py:worker" in s:
            tail = s.split("wait_probe.py:worker", 1)[1].strip(";").split(";")
            for depth in range(min(len(tail), 4)):
                stacks[";".join(tail[: depth + 1])] += count
    print("worker stacks", stacks.most_common(14))


if __name__ == "__main__":
    for filename in sys.argv[1:]:
        describe(Path(filename))
