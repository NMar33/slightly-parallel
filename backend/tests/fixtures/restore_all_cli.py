"""Restore a saved fixture session, or report why the CLI cannot resume it."""

import os
import runpy
import sys
from pathlib import Path

session, transcript = map(Path, sys.argv[1:3])
tool = sys.argv[3]
transcript.with_suffix(".attempt").write_text(session.stem, encoding="utf-8")
try:
    mode = session.read_text(encoding="utf-8")
except FileNotFoundError:
    print(f"No saved session file for {session.stem}.", flush=True)
    raise SystemExit(7) from None

if mode == "exit":
    print("Resume handshake failed before the composer opened.", flush=True)
    raise SystemExit(9)
if mode == "password":
    print("[sudo] password for restore-fixture: ", end="", flush=True)
    transcript.write_text(sys.stdin.readline(), encoding="utf-8")
    raise SystemExit(1)

os.environ["SP_FAKE_LIVE_INPUT"] = "1"
prompt = Path(__file__).with_name("fake_agent_prompt.py")
sys.argv = [str(prompt), str(transcript), tool]
runpy.run_path(str(prompt), run_name="__main__")
