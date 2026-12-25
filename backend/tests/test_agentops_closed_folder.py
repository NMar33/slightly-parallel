"""A project folder that cannot be opened hides its agents from the server. It does not end their work."""
import pytest
from fastapi import HTTPException

from backend import memberships, msgledger
from backend.agentops import contract as c, delivery
from backend.agentops.store import Store
from tests.conftest import closed_folder, needs_closed_folders
from tests.test_agentops_org import ATLAS, NOVA, world  # noqa: F401
from tests.test_agentops_requests import call, prepare, setup_team


@pytest.mark.strict_membership
@needs_closed_folders
def test_a_closed_project_folder_does_not_end_the_work_of_its_agents(world):  # noqa: F811
    # Nova's chat is at home in another project and joined this one.
    projects = world.data_root / "projects"
    (projects / "base" / "chats").mkdir(parents=True)
    (projects / "app" / "chats" / NOVA).rename(projects / "base" / "chats" / NOVA)
    meta = projects / "base" / "chats" / NOVA / "meta.json"
    meta.write_text(meta.read_text(encoding="utf-8").replace('"project": "app"', '"project": "base"'), encoding="utf-8")
    memberships.write(world.data_root, NOVA, "join", "app")
    ids, seat = setup_team(world)
    request = call(world, "ops_request", "one", ATLAS, **prepare(world, ids, seat, "Atlas"))
    assert request["executor"] == NOVA
    with Store.open(world.data_root, "operator", world, write=True) as store:
        store.edit(store.get(c.Hub, ids["Vega"]), "lead", purpose="coordinate")
        store.edit(store.get(c.Hub, ids["Sol"]), "lead", purpose="coordinate", manager_id=ids["Vega"])

    def state():
        with Store.open(world.data_root, "operator", world) as store:
            return store.get(c.Request, request["request"]).status, store.get(c.Attempt, request["attempt"]).status

    before, told = state(), len(msgledger.read_rows(world.data_root))
    with closed_folder(projects / "base"):
        for _ in range(2):
            with pytest.raises((PermissionError, HTTPException)):   # the server tries again a few seconds later
                delivery.flush(world, None)
        assert state() == before and len(msgledger.read_rows(world.data_root)) == told
    delivery.flush(world, None)
    assert state()[0] == before[0] and not any("unavailable" in m["text"] for m in msgledger.read_rows(world.data_root))
