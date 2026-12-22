"""Count authorized mirrors without changing the input generation."""
import pytest
from starlette.websockets import WebSocketDisconnect

from tests.test_agentops_mirrors import focus, receive, screen  # noqa: F401


def test_only_admitted_views_count(screen):  # noqa: F811
    e = screen
    with e.connect(e.first) as first:
        receive(first)
        assert receive(first)["view_count"] == 1
        before = focus(first, 80)
        with e.connect(e.second) as second:
            receive(second)
            assert receive(first) == receive(second) == before | {"view_count": 2}
        assert receive(first) == before
        e.access.remove("Nova")
        with e.connect(e.second) as rejected, pytest.raises(WebSocketDisconnect) as error:
            receive(rejected)
        assert error.value.code == 4403
        first.send_json(dict(type="resize", generation=before["generation"], cols=90, rows=30))
        assert receive(first) == before | {"cols": 90}
