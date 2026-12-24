"""Enter alone, sent to a live terminal, is an Enter.

Text is pasted through a tmux buffer, and tmux makes no buffer from empty
text. The type route used to answer 409 «The terminal has closed. Nothing was
typed.» for Enter alone, while the terminal lived.
"""

from __future__ import annotations

from backend import termlib
from tests.test_terminal import _on, _open, _wait_screen, env, needs_tmux  # noqa: F401 — env is a fixture

#: Prints one numbered row per line it reads: what reached the shell, and how many times.
COUNT_LINES = r"""n=0; printf 'rea%s\n' dy; while IFS= read -r x; do n=$((n+1)); printf 'line-%s[%s]\n' "$n" "$x"; done"""


@needs_tmux
def test_enter_with_no_text_reaches_a_live_terminal_once(env) -> None:  # noqa: F811
    client, root, _ = env
    _on(client)
    sid = _open(client)["id"]
    termlib.wait_for_prompt(root, sid)
    type_url = f"/api/terminal/sessions/{sid}/type"
    assert client.post(type_url, json={"text": COUNT_LINES, "enter": True}).status_code == 200
    assert "\nready" in _wait_screen(root, sid, "\nready")

    reply = client.post(type_url, json={"text": "", "enter": True})

    assert termlib.alive_tmux(root, sid) and termlib.get(root, sid) is not None, "the terminal must be alive here"
    assert reply.status_code == 200, f"Enter alone to a live terminal was answered {reply.status_code}: {reply.text}"
    # A second line, with text: numbered 2 only when exactly one Enter came before it.
    assert client.post(type_url, json={"text": "after", "enter": True}).status_code == 200
    screen = _wait_screen(root, sid, "[after]")
    counted = [line.rstrip() for line in screen.splitlines() if line.startswith("line-")]
    assert counted == ["line-1[]", "line-2[after]"], screen.rstrip()


@needs_tmux
def test_empty_text_is_refused_only_by_a_closed_terminal(env) -> None:  # noqa: F811
    client, root, _ = env
    _on(client)
    sid = _open(client)["id"]
    type_url = f"/api/terminal/sessions/{sid}/type"
    assert client.post(type_url, json={"text": ""}).status_code == 200

    assert termlib.tmux(root, "kill-session", "-t", termlib.PREFIX + sid).returncode == 0

    for enter in (False, True):
        reply = client.post(type_url, json={"text": "", "enter": enter})
        assert reply.status_code == 409, f"enter={enter}: {reply.text}"
