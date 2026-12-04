"""Render active AnyIO worker wall-clock samples from wait_profile.py as SVG."""

import json
import sys
from collections import Counter, defaultdict
from html import escape
from pathlib import Path


def render(trace, destination):
    prefix = Counter()
    for stack, count in trace["stacks"].items():
        frames = stack.split(";")
        if "wait_probe.py:worker" not in frames:
            continue
        tail = frames[frames.index("wait_probe.py:worker") :]
        for depth in range(len(tail) + 1):
            prefix[tuple(tail[:depth])] += count
    width = 1400
    total = prefix[()]
    if not total:
        raise ValueError("no sampled request workers")
    levels = max(map(len, prefix))
    height = levels * 21 + 70
    svg = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}">',
        '<rect width="100%" height="100%" fill="white"/>',
        f'<text x="8" y="22" font-family="sans-serif">Active HTTP workers · {total} wall-clock samples · hover for counts</text>',
    ]
    offsets: dict[tuple[str, ...], float] = {(): 0}
    next_x: defaultdict[tuple[str, ...], float] = defaultdict(float)
    for path in sorted(prefix):
        if not path:
            continue
        parent = path[:-1]
        x = offsets[parent] + next_x[parent]
        w = width * prefix[path] / total
        next_x[parent] += w
        offsets[path] = x
        if w < 0.6:
            continue
        y = height - len(path) * 21 - 8
        label = escape(path[-1])
        hue = (sum(map(ord, path[-1])) % 50) + 8
        svg.append(
            f"<g><title>{label} · {prefix[path]} ({prefix[path] / total:.1%})</title>"
            f'<rect x="{x:.2f}" y="{y}" width="{max(0.4, w - 0.4):.2f}" height="20" fill="hsl({hue},85%,72%)"/>'
        )
        if w > 30:
            svg.append(
                f'<text x="{x + 2:.2f}" y="{y + 14}" font-family="monospace" font-size="11">{escape(path[-1][: int((w - 4) / 7)])}</text>'
            )
        svg.append("</g>")
    destination.write_text("".join(svg) + "</svg>\n")


if __name__ == "__main__":
    render(json.loads(Path(sys.argv[1]).read_text()), Path(sys.argv[2]))
