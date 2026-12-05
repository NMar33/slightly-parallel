"""An Ink-style TUI for terminal stream tests (tk_d48702cb).

Prints some history, then a paragraph whose first row is exactly ``cols``
characters wide (Cyrillic, two bytes a character), then redraws the whole
block every 200 ms the way Ink's log-update does: erase the previous frame
line by line going up (``ESC[2K ESC[1A``), back to column 1, print the new
frame. The spinner line changes every frame.

    python3 ink_spinner.py COLS FRAMES
"""
import sys
import time

COLS = int(sys.argv[1]) if len(sys.argv) > 1 else 82
FRAMES = int(sys.argv[2]) if len(sys.argv) > 2 else 40
w = sys.stdout.buffer


def out(s: str) -> None:
    w.write(s.encode())
    w.flush()


for i in range(30):
    out(f"  earlier line {i:02d}   над причалом подняли красный флаг;\r\n")
base = "A--- У нового маяка утром проверяют фонарь, лестницу и сигнальные флажки на ветру."
first = (base + "а" * COLS)[:COLS]
para = [first, "A-------- Дежурный записывает показания барометра и отправляет смотрителю мыса.",
        "A---- После отлива бригада осматривает ступени причала и убирает старые водоросли.",
        "A-- Под навесом хранятся запасные стекла фонарей."]
spin = "·✢✳✶✻✽"
prev = 0
for f in range(FRAMES):
    lines = [""] + para + [""] + [f"{spin[f % len(spin)]} Baking… ({f}s · esc to interrupt) · 1 shell still running", ""]
    erase = "".join("\x1b[2K" + ("\x1b[1A" if i < prev - 1 else "") for i in range(prev)) + ("\x1b[G" if prev else "")
    out(erase + "\n".join(lines))
    prev = len(lines)
    time.sleep(0.2)
out("\r\nink-spinner-done\r\n")
time.sleep(600)
