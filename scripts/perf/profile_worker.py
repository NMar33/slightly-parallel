"""Private child process used by the profile controller for exactly one sample."""
import argparse
import asyncio
from importlib.util import module_from_spec, spec_from_file_location
import json
import os
import resource
import sys
from datetime import datetime
from pathlib import Path

from profile_guard import MIB

FILE_LIMIT = 1024 * MIB


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tree", type=Path, required=True)
    parser.add_argument("--at", type=datetime.fromisoformat, required=True)
    modes = ("full", "miniature")
    control_path = Path(__file__).with_name("profile_control.py")
    if control_path.is_file():
        modes += ("aa", "injected")
    parser.add_argument("--mode", choices=modes, required=True)
    parser.add_argument("--side", choices=("base", "candidate"), required=True)
    parser.add_argument("--scratch", type=Path, required=True)
    args = parser.parse_args()
    work = args.scratch.resolve()
    if (work.parent != Path("/tmp") or not work.name.startswith("sp-profile-") or Path.home() != work
            or work.stat().st_mode & 0o077 or (work / "data").exists()):
        parser.error("profile workers require a new private controller directory")
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_FSIZE, (FILE_LIMIT, FILE_LIMIT))
    try:
        if args.mode in ("aa", "injected"):
            spec = spec_from_file_location("profile_control", control_path)
            if spec is None or spec.loader is None:
                raise ImportError("Cannot load local profile controls")
            controls = module_from_spec(spec)
            spec.loader.exec_module(controls)
            result = asyncio.run(controls.control(args.tree, work, args.at,
                                         injected=args.mode == "injected" and args.side == "candidate"))
        else:
            from profile_sample import sample
            result = asyncio.run(sample(args.tree, work, at=args.at, miniature=args.mode == "miniature"))
    except Exception as exc:  # noqa: BLE001 - persist the reason before the controller cleans up the tree
        result = {"error": type(exc).__name__ + ": " + str(exc)[:1000]}
    result_file = work / "result.json"
    with result_file.open("x", encoding="utf-8") as stream:
        json.dump(result, stream, allow_nan=False)
        stream.flush()
        os.fsync(stream.fileno())
    return int("error" in result)


if __name__ == "__main__":
    sys.exit(main())
