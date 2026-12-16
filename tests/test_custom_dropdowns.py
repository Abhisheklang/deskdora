"""Pickers rule: no OS/browser inbuilt pickers in the shipped UI.

Every dropdown is the app's own custom component (one menu style
across every form, keyboard accessible, click-outside close);
there are no native select elements and no date/time inputs in
either shipped page.
"""
import os
import re

STATIC = os.path.join(os.path.dirname(__file__), "..", "src",
                      "deskdora", "static")


def _read(name):
    with open(os.path.join(STATIC, name), encoding="utf-8") as fh:
        return fh.read()


def test_no_native_pickers_in_shipped_ui():
    for name in ("index.html", "companion.html"):
        text = _read(name)
        assert "<select" not in text, name
        assert "<datalist" not in text, name
        assert not re.search(
            r'type\s*=\s*"(date|time|datetime-local|month|week)"',
            text), name


def test_custom_dropdown_component_present():
    text = _read("index.html")
    for marker in ("function initDropdown(", "function ddSetOptions(",
                   'aria-haspopup", "listbox"', "ArrowDown",
                   "ArrowUp", "Escape", "ddCloseAll"):
        assert marker in text, marker
    # Every former native control keeps its id on the custom one.
    for control_id in ("plannerSelect", "queuePlanner", "cfgPlanner",
                       "provSelect", "provModel", "custProtocol",
                       "cfgAut-files", "cfgAut-money", "cfgEdge",
                       "featEdge", "perrModel", "wizProvider",
                       "wizCustProtocol"):
        assert f'id="{control_id}"' in text, control_id
    assert 'class="dd snd-tone"' in text
    assert 'id="wizModel"' in text
