"""One Registry check. Hold the per-project lock, never the journal, during I/O."""
from __future__ import annotations

import hashlib
import json
from contextlib import ExitStack, contextmanager

from fastapi import HTTPException

from .. import file_safety, memberships
from . import commands, contract as c, existing_folder, preview, registry, registry_compare, registry_facts, scan_notice
from .store import Store, refuse


def _guard(store, body):
    project = body["project"]
    commands.check_actor(store, body)
    commands.admit(store.view_store.data_root, "ops_resource", body, store=store)
    return authorize(store, project)


def authorize(store, project):
    if store.actor != "operator" and store.actor not in registry.scan_recipients(store, project):
        refuse(c.ErrorCode.FORBIDDEN, "Only a current coordinator can scan")
    settings = registry.settings(store, project)
    if not settings or not settings.scan_roots:
        refuse(c.ErrorCode.VERSION_CONFLICT, "No scan roots", 409)
    return settings


@contextmanager
def _session(view, actor, body, *, write=False):
    root = view.data_root
    with memberships.locked(root), Store.open(root, actor, view, write=write) as store:
        yield store, _guard(store, body)


def _reserve(stack, root, project):
    key = hashlib.sha256(project.encode()).hexdigest()
    try:
        stack.enter_context(file_safety.acquire_flock(root / "agentops" / f"scan-{key}.lock", timeout_s=0))
    except file_safety.FileSafetyError:
        refuse(c.ErrorCode.OCCUPIED, "Scan already running", 409)


class ScanInterrupted(Exception):
    """The server could not confirm the original root and restore epoch."""


def _current(run_current, job):
    if run_current is None:
        return job()
    results = []
    if run_current(lambda _root: results.append(job())) == "ran":
        return results[0]
    raise ScanInterrupted


def run(view, actor, body, *, run_current=None, scheduled=None):
    """The timer protects short journal turns with the server's data root lock."""
    project = body["project"]

    def prepare():
        with _session(view, actor, body) as (store, settings):
            if scheduled is not None and not scheduled(store, settings):
                return None
            request = {k: v for k, v in body.items() if k != "preview"} if body.get("preview") else body
            _, receipt = store.check_receipt("ops_resource", request)
            if body.get("preview"):
                commands.check_cursor(store, body)
                return preview.Preview(store).response({"cursor": store.cursor}, project)
            if receipt:
                return json.loads(receipt[1])
            commands.check_cursor(store, body)
            _reserve(stack, view.data_root, project)
            return settings, registry_compare.tracked(store, project), registry.shared_directory(store, project)

    with ExitStack() as stack:
        prepared = _current(run_current, prepare)
        if not isinstance(prepared, tuple):
            return prepared
        settings, resources, shared = prepared
        # Only registered paths permit deeper probes. Candidates come from this inventory.
        facts = registry_facts.compare(settings.scan_roots, resources)

        if shared:
            try:
                info = shared.stat()
            except (OSError, ValueError):
                info = None
            for path, actual in facts.inventory.identities.items():
                if existing_folder.is_project(path, shared, actual if info else None, info):
                    facts.found.pop(("directory", path), None)

        notify = False

        def commit(*, overflow=False):
            with _session(view, actor, body, write=True) as (current, latest):
                def apply():
                    nonlocal notify
                    commands.check_cursor(current, body)
                    if latest != settings or resources != registry_compare.tracked(current, project):
                        refuse(c.ErrorCode.VERSION_CONFLICT, "Registry changed during scan", 409)
                    if overflow:
                        row = current.add(c.Observation, "scan", source="timer", external_id=project,
                                          at=c.timestamp(), fact="scan:error:1")
                    else:
                        row = registry_compare.publish(current, project, facts)
                    assert row is not None
                    notify = row.scan_notice is not None
                    return {"observation_id": row.id}

                return current.once("ops_resource", body, apply)

        try:
            result = _current(run_current, commit)
        except HTTPException as exc:
            if exc.status_code != 413:
                raise
            # No partial publication. Preserve the previous candidate list and record the failure.
            return _current(run_current, lambda: commit(overflow=True))

    if notify:
        scan_notice.send(view, run_current=run_current, observation=result["observation_id"])
    return result
