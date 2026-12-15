"""Confirmation cards in plain words (2026-12-09 fix).

The defect: the confirmation cards (phone companion and desktop
modal) printed the pending step's raw JSON under the question, and
the description the agent handed the gate was a raw dict repr
("click {'role': 'push button', ...}").  A non-technical user
cannot judge raw action data.  The cards now show a one-sentence
plain-words summary built by agent.confirmation_summary, carried
in the status payload as pending_confirmation["summary"], and the
gate description is describe_step's readable line.  These tests
pin the wording for every action type the planner may emit, the
fallbacks, and the shipped HTML (no JSON dump left in either
card)."""
import os
import threading
import time

import pytest
from fastapi.testclient import TestClient

from deskdora import server
from deskdora.agent import confirmation_summary, describe_step
from deskdora.planners import ALLOWED_ACTIONS

STATIC = os.path.join(os.path.dirname(__file__), "..", "src",
                      "deskdora", "static")

CASES = {
    "launch": ({"action": "launch", "command": "thunar /home/user/Downloads"},
               "thunar /home/user/Downloads"),
    "click": ({"action": "click",
               "target": {"role": "push button",
                          "name_contains": "Delete", "nth": 0}},
              "Delete"),
    "double_click": ({"action": "double_click",
                      "target": {"name_contains": "Report.pdf"}},
                     "Report.pdf"),
    "click_at": ({"action": "click_at", "x": 120, "y": 340}, "120"),
    "type": ({"action": "type", "text": "hello there",
              "target": {"name_contains": "Message"}}, "hello there"),
    "key": ({"action": "key", "key": "ctrl+s"}, "ctrl+s"),
    "scroll": ({"action": "scroll", "direction": "up"}, "up"),
    "wait": ({"action": "wait", "seconds": 3}, "3"),
    "extract": ({"action": "extract", "pattern": "total is (\\d+)",
                 "name": "total"}, "total"),
    "read_clipboard": ({"action": "read_clipboard"}, "clipboard"),
    "build_sheet": ({"action": "build_sheet", "source": "clipboard",
                     "save_as": "report"}, "report"),
    "mcp_tool": ({"action": "mcp_tool", "server": "files",
                  "tool": "search", "arguments": {"q": "report"}},
                 "search"),
    "browser_goto": ({"action": "browser_goto",
                      "url": "https://example.com"}, "example.com"),
    "done": ({"action": "done", "answer": "all sorted"}, "Finish"),
    "fail": ({"action": "fail", "reason": "the window is gone"},
             "the window is gone"),
}


def test_cases_cover_every_allowed_action():
    assert set(CASES) == ALLOWED_ACTIONS


@pytest.mark.parametrize("action", sorted(CASES))
def test_summary_is_plain_words_for_each_action(action):
    step, needle = CASES[action]
    summary = confirmation_summary(step)
    assert isinstance(summary, str) and summary.endswith(".")
    assert needle in summary
    # Plain words, never raw step data.
    assert "{" not in summary and "}" not in summary
    assert '"action"' not in summary


def test_type_summary_shows_the_full_text_untruncated():
    long_text = ("Please delete every file in the shared folder and "
                 "confirm the transfer of 250 dollars to the new "
                 "account today")
    summary = confirmation_summary({"action": "type", "text": long_text})
    assert long_text in summary


def test_terminal_context_is_called_out_in_plain_words():
    for step in ({"action": "type", "text": "rm -rf x",
                  "context": "terminal"},
                 {"action": "key", "key": "Return",
                  "context": "terminal"},
                 {"action": "build_sheet", "save_as": "r",
                  "context": "terminal"}):
        assert "terminal" in confirmation_summary(step)


def test_click_without_a_name_warns_instead_of_dumping():
    summary = confirmation_summary({"action": "click", "target": {}})
    assert "check the screen" in summary
    assert "{" not in summary


def test_unknown_and_broken_steps_fall_back_to_plain_words():
    for step in ({"action": "teleport"}, {"no_action": True},
                 None, "click", 42, []):
        summary = confirmation_summary(step)
        assert isinstance(summary, str) and summary
        assert "{" not in summary and "}" not in summary


def test_file_op_move_is_named_in_plain_words():
    step = {"action": "click", "target": {"name_contains": "Paste"},
            "file_op": {"op": "move", "files": [
                {"src": "/home/user/a.txt",
                 "dst": "/home/user/docs/a.txt"},
                {"src": "/home/user/b.txt",
                 "dst": "/home/user/docs/b.txt"}]}}
    summary = confirmation_summary(step)
    assert "moves /home/user/a.txt to /home/user/docs/a.txt" in summary
    assert "1 more file" in summary


def test_gate_description_is_the_readable_line():
    # agent.py hands describe_step(step) to the gate now; the old
    # f-string produced a raw dict repr as the description.
    step = CASES["click"][0]
    assert describe_step(step) == "Click Delete"


def _pending_payload(step):
    result = {}
    thread = threading.Thread(
        target=lambda: result.setdefault(
            "approved", server.MANAGER.ui_policy(
                step, describe_step(step))),
        daemon=True)
    thread.start()
    client = TestClient(server.app)
    deadline = time.time() + 10
    payload = None
    while time.time() < deadline:
        body = client.get("/api/status").json()
        if body.get("pending_confirmation"):
            payload = body["pending_confirmation"]
            break
        time.sleep(0.05)
    assert payload is not None
    server.MANAGER.answer_confirmation(payload["id"], True)
    thread.join(timeout=10)
    assert result["approved"] is True
    return payload


def test_status_payload_carries_the_plain_summary():
    step = CASES["click"][0]
    payload = _pending_payload(step)
    assert payload["summary"] == confirmation_summary(step)
    assert payload["summary"] == "Click 'Delete'."
    assert payload["description"] == "Click Delete"


def test_cards_never_render_raw_step_json():
    for name in ("companion.html", "index.html"):
        with open(os.path.join(STATIC, name)) as fh:
            html = fh.read()
        assert "JSON.stringify(st.pending_confirmation.step" not in html
        assert "JSON.stringify(p.step" not in html
        assert "pending_confirmation.summary" in html or \
            "p.summary" in html


def test_companion_card_has_a_plain_fallback_for_every_action():
    with open(os.path.join(STATIC, "companion.html")) as fh:
        html = fh.read()
    assert "describeStepPlain" in html
    for action in ALLOWED_ACTIONS:
        assert f'"{action}"' in html or f'case "{action}"' in html, action
