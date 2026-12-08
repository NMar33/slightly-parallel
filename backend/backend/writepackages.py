"""Publish a complete local write package with one directory rename."""

from __future__ import annotations

import json
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any

from .file_safety import atomic_write
from .hookshared import sync_directory


def publish(destination: Path, manifest: dict[str, Any], images: dict[str, bytes]) -> None:
    """The caller holds the operation lock. An existing package wins."""
    parent = destination.parent
    parent.mkdir(parents=True, exist_ok=True)
    prefix = f".sp-write-stage-{destination.name}-"
    for abandoned in parent.glob(f"{prefix}*"):
        if not abandoned.is_symlink():
            shutil.rmtree(abandoned)
    staged = Path(tempfile.mkdtemp(prefix=prefix, dir=parent))
    try:
        for name, image in images.items():
            atomic_write(staged / name, image, mode=0o600)
        atomic_write(staged / "manifest.json", json.dumps(manifest, ensure_ascii=False) + "\n", mode=0o600)
        sync_directory(staged)
        os.rename(staged, destination)
        sync_directory(parent)
    finally:
        if staged.exists():
            shutil.rmtree(staged)
