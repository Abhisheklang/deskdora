"""Perception: read the desktop through the AT-SPI accessibility tree.

The tree is flattened into a numbered list of *elements* - the same trick
browser-automation tools use with the DOM.  The planner picks an element
(by number, or by a role/name query resolved at execution time) instead of
guessing pixels, which is what makes the agent reliable.
"""
from __future__ import annotations
import logging

import time
from dataclasses import dataclass, field, asdict

from .safety import is_denied_app, is_secure_role

log=logging.getLogger(__name__)

try:
    import pyatspi
except ImportError:  # AT-SPI bindings not installed (e.g. CI, docs builds)
    pyatspi = None  # type: ignore[assignment]


def _require_pyatspi() -> None:
    if pyatspi is None:
        raise RuntimeError(
            "pyatspi is not available: install python3-pyatspi and run inside "
            "a desktop session with accessibility access enabled (see README requirements)."
        )

# Roles worth handing to a planner: things you can click, type into, read,
# or select.  Pure layout containers are walked but not listed.
# "password text" is deliberately absent: a secure field is never listed,
# its value is never read, and nothing under it is walked.  The same rule
# covers whole password-manager apps, which are never observed at all.
ACTIONABLE_ROLES = {
    "push button", "toggle button", "check box", "radio button",
    "menu", "menu item", "check menu item", "radio menu item",
    "text", "combo box", "list item", "page tab",
    "table cell", "link", "icon", "slider", "spin button", "tree item",
    "tab", "tool bar button", "split button", "label",
}

MAX_ELEMENTS = 400
MAX_NODES = 30000
MAX_TEXT_CHARS = 20000
_INVALID = -2147483648


@dataclass
class Element:
    idx: int
    app: str
    window: str
    role: str
    name: str = ""
    label: str = ""            # text of a LABELLED_BY relation (form labels)
    description: str = ""
    x: int = 0
    y: int = 0
    w: int = 0
    h: int = 0
    actions: list = field(default_factory=list)
    editable: bool = False
    focused: bool = False
    sensitive: bool = True     # False = greyed-out control (cannot be used)
    text: str = ""             # own text content (truncated)
    path: tuple = ()           # child-index path from the application node

    def __post_init__(self):
        # Defence in depth for every driver, not only AT-SPI: however an
        # element was built, a secure field or a password-manager app
        # carries no value, no description and no editable flag out of
        # this constructor.  Observation then drops it from the list.
        if is_secure_role(self.role) or is_denied_app(self.app) \
                or is_denied_app(self.window):
            self.text = ""
            self.description = ""
            self.editable = False
            self.name = ""
            self.label = ""
            self.window = ""

    @property
    def center(self):
        return (self.x + self.w // 2, self.y + self.h // 2)

    def signature(self):
        return (self.app, self.role, self.name, self.label)

    def to_dict(self):
        d = asdict(self)
        d["path"] = list(self.path)
        if is_secure_role(self.role) or is_denied_app(self.app):
            d["text"] = ""
            d["description"] = ""
            d["editable"] = False
            d["name"] = ""
            d["label"] = ""
            d["window"] = ""
        return d


@dataclass
class Observation:
    elements: list               # list[Element]
    windows: list                # list[str] window titles, active first-ish
    texts: dict                  # window title -> visible text (for extraction)
    taken_at: float = 0.0

    def __post_init__(self):
        # One choke point for every platform driver: secure fields and
        # password-manager elements never reach a planner, a log, the
        # companion or a screenshot caption, however they were read.
        # Survivors are renumbered so [idx] labels stay dense.
        kept = []
        for el in self.elements or []:
            if is_secure_role(getattr(el, "role", "")) \
                    or is_denied_app(getattr(el, "app", "")) \
                    or is_denied_app(getattr(el, "window", "")):
                continue
            el.idx = len(kept)
            kept.append(el)
        self.elements = kept
        self.windows = [w for w in (self.windows or [])
                        if not is_denied_app(w)]
        self.texts = {key: value for key, value in (self.texts or {}).items()
                      if not is_denied_app(key)}

    def find(self, role=None, name_contains=None, label_contains=None,
             app_contains=None, exact_name=None):
        """Return elements matching all given criteria (case-insensitive)."""
        out = []
        for el in self.elements:
            if role and el.role != role:
                continue
            if exact_name is not None and el.name != exact_name:
                continue
            if name_contains and name_contains.lower() not in el.name.lower():
                continue
            if label_contains and label_contains.lower() not in el.label.lower():
                continue
            if app_contains and app_contains.lower() not in el.app.lower():
                continue
            out.append(el)
        return out

    def summary_for_planner(self, limit=120):
        """Compact element list for an LLM prompt."""
        lines = []
        for el in self.elements[:limit]:
            bits = f"[{el.idx}] {el.role}"
            if el.name:
                bits += f" '{el.name}'"
            if el.label:
                bits += f" (label: {el.label})"
            if el.editable:
                bits += " <editable>"
            # Only plain text values are ever shown.  A secure field is
            # not in the list at all, and this stays true even if one
            # is appended by hand after construction.
            if el.text and el.role == "text" \
                    and not is_secure_role(el.role) \
                    and not is_denied_app(el.app):
                bits += f" = '{el.text[:40]}'"
            lines.append(bits)
        marks = getattr(self, "vision_marks", None)
        if marks:
            from .vision import marks_summary
            lines.append(
                "The accessibility tree was empty, so these labels "
                "were read from a screenshot with local OCR. To "
                "click one, use click_at with its centre; that "
                "always asks the user first.")
            lines.append(marks_summary(marks))
        return "\n".join(lines)


def _extents(node):
    try:
        ext = node.queryComponent().getExtents(pyatspi.DESKTOP_COORDS)
        return ext.x, ext.y, ext.width, ext.height
    except Exception:
        return _INVALID, _INVALID, 0, 0


def _valid(x, y, w, h):
    return x != _INVALID and y != _INVALID and w > 0 and h > 0 and x > -10000 and y > -10000


def _label_of(node):
    try:
        for rel in node.getRelationSet():
            if rel.getRelationType() == pyatspi.RELATION_LABELLED_BY:
                tgt = rel.getTarget(0)
                if tgt is not None and tgt.name:
                    return tgt.name
    except Exception as _exc:
        log.warning('suppressed error in perception: %s',_exc)
    return ""


def _own_text(node, cap=300):
    try:
        ti = node.queryText()
        n = ti.characterCount
        if n <= 0:
            return ""
        return ti.getText(0, min(n, cap))
    except Exception:
        return ""


def observe(max_depth=14):
    _require_pyatspi()
    """Walk the whole desktop and return an Observation."""
    desktop = pyatspi.Registry.getDesktop(0)
    elements = []
    windows = []
    texts = {}
    budget = [MAX_NODES]

    def walk(node, app_name, window_title, path, depth):
        if budget[0] <= 0 or depth > max_depth or node is None:
            return
        budget[0] -= 1
        try:
            role = node.getRoleName()
        except Exception:
            return
        if is_secure_role(role):
            # Never read the name, value or children of a secure field.
            return
        try:
            if node.getState().contains(pyatspi.STATE_PROTECTED):
                return
        except Exception:
            pass
        name = ""
        try:
            name = node.name or ""
        except Exception as _exc:
            log.warning('suppressed error in perception: %s',_exc)
        if role in ("frame", "dialog", "alert", "window") and name:
            window_title = name
            if name not in windows:
                windows.append(name)
        x, y, w, h = _extents(node)
        # Collect readable text for extraction (documents, pages, labels).
        # Terminal content is never collected: it carries
        # commands and secrets to the planner.
        if role in ("text", "paragraph", "document", "document frame",
                    "heading", "static", "label"):
            t = _own_text(node, cap=4000) if role != "label" else name
            if t:
                key = window_title or app_name
                cur = texts.get(key, "")
                if len(cur) < MAX_TEXT_CHARS:
                    texts[key] = (cur + "\n" + t)[:MAX_TEXT_CHARS]
        if role in ACTIONABLE_ROLES and _valid(x, y, w, h) and len(elements) < MAX_ELEMENTS:
            try:
                states = node.getState()
                editable = states.contains(pyatspi.STATE_EDITABLE)
                focused = states.contains(pyatspi.STATE_FOCUSED)
                sensitive = states.contains(pyatspi.STATE_SENSITIVE)
            except Exception:
                editable = focused = False
                sensitive = True
            acts = []
            try:
                qa = node.queryAction()
                acts = [qa.getName(i) for i in range(qa.nActions)]
            except Exception as _exc:
                log.warning('suppressed error in perception: %s',_exc)
            elements.append(Element(
                idx=len(elements), app=app_name, window=window_title,
                role=role, name=name, label=_label_of(node),
                x=x, y=y, w=w, h=h, actions=acts, editable=editable,
                focused=focused, sensitive=sensitive,
                # Plain text only.  Password values are never read.
                text=_own_text(node) if role == "text" else "",
                path=tuple(path),
            ))
        try:
            for i in range(node.childCount):
                walk(node.getChildAtIndex(i), app_name, window_title,
                     path + [i], depth + 1)
        except Exception as _exc:
            log.warning('suppressed error in perception: %s',_exc)
        # Some GtkTreeViews (settings lists, spreadsheets) expose their
        # rows ONLY through the Table interface, not as tree children.
        # Enumerate cells so the planner can see and click them.
        if role in ("table", "tree table"):
            try:
                qt = node.queryTable()
                rows = min(qt.nRows, 200)
                cols = min(qt.nColumns, 20)
                seen_ids = set()
                for r in range(rows):
                    for c in range(cols):
                        try:
                            cell = qt.getAccessibleAtRowColumn(r, c)
                        except Exception:
                            cell = None
                        if cell is None or id(cell) in seen_ids:
                            continue
                        seen_ids.add(id(cell))
                        walk(cell, app_name, window_title,
                             path + [("cell", r, c)], depth + 1)
            except Exception as _exc:
                log.warning('suppressed error in perception: %s',_exc)

    for i in range(desktop.childCount):
        app = desktop.getChildAtIndex(i)
        if app is None:
            continue
        if is_denied_app(app.name):
            # A password manager or secure prompt is not observed at
            # all: no elements, no window title, no extracted text.
            continue
        walk(app, app.name or f"app{i}", "", [i], 0)
    return Observation(elements=elements, windows=windows, texts=texts,
                       taken_at=time.time())


def refind(element):
    _require_pyatspi()
    """Re-locate an element from a previous observation.

    Follows the stored child-index path first and verifies the signature;
    falls back to a fresh observation search by signature.  Returns a fresh
    Element (current bounds) or None.
    """
    if is_secure_role(element.role) or is_denied_app(element.app):
        # Never re-locate a secure field or a denied app for action.
        return None
    desktop = pyatspi.Registry.getDesktop(0)
    try:
        node = desktop
        ok = True
        for seg in element.path:
            if isinstance(seg, tuple) and len(seg) == 3 and seg[0] == "cell":
                node = node.queryTable().getAccessibleAtRowColumn(seg[1], seg[2])
            else:
                node = node.getChildAtIndex(seg)
            if node is None:
                ok = False
                break
        if ok and node is not None:
            # Ancestry: the app at path[0] must be the same app,
            # never a denied one, whatever shifted.
            try:
                app_node = desktop.getChildAtIndex(element.path[0]) \
                    if element.path else None
                app_name = app_node.name if app_node else ""
            except Exception:
                return None
            if not app_name or is_denied_app(app_name) or \
                    app_name != element.app:
                return None
            role = node.getRoleName()
            if is_secure_role(role):
                return None
            name = node.name or ""
            if role == element.role and name == element.name and \
                    _label_of(node) == element.label:
                x, y, w, h = _extents(node)
                if _valid(x, y, w, h):
                    try:
                        sens = node.getState().contains(
                            pyatspi.STATE_SENSITIVE)
                    except Exception:
                        sens = True
                    fresh = Element(idx=element.idx, app=element.app,
                                    window=element.window, role=role, name=name,
                                    label=element.label, x=x, y=y, w=w, h=h,
                                    sensitive=sens,
                                    path=element.path)
                    return fresh
    except Exception as _exc:
        log.warning('suppressed error in perception: %s',_exc)
    obs = observe()
    for cand in obs.elements:
        if cand.app == element.app and cand.role == element.role \
                and cand.name == element.name \
                and cand.label == element.label:
            return cand
    # No cross-app fallback. A same-name element in another app,
    # including a password manager, is not this element.
    return None


def _node_for(element):
    """The live AT-SPI node for a previously observed element, or
    None. Secure fields and denied apps resolve to None, always."""
    _require_pyatspi()
    if is_secure_role(element.role) or is_denied_app(element.app):
        return None
    desktop = pyatspi.Registry.getDesktop(0)
    node = desktop
    try:
        if not element.path:
            return None
        app_node = desktop.getChildAtIndex(element.path[0])
        if app_node is None or is_denied_app(app_node.name) or \
                app_node.name != element.app:
            return None
        for seg in element.path:
            if isinstance(seg, tuple) and len(seg) == 3 \
                    and seg[0] == "cell":
                node = node.queryTable().getAccessibleAtRowColumn(
                    seg[1], seg[2])
            else:
                node = node.getChildAtIndex(seg)
            if node is None:
                return None
        if is_secure_role(node.getRoleName()):
            return None
        if node.getRoleName() != element.role:
            return None
        if (node.name or "") != element.name:
            return None
        if _label_of(node) != element.label:
            return None
    except Exception:
        return None
    return node


def press_element(element):
    """AT-SPI action on one element (background mode): no pointer
    movement, no focus change. True when the action ran."""
    node = _node_for(element)
    if node is None:
        return False
    try:
        action = node.queryAction()
        if action.nActions < 1:
            return False
        return bool(action.doAction(0))
    except Exception:
        return False


def set_element_value(element, text):
    """Set an editable element's text through AT-SPI. Secure
    fields never resolve, so a password cannot be set this way."""
    node = _node_for(element)
    if node is None:
        return False
    try:
        if not node.getState().contains(pyatspi.STATE_EDITABLE):
            return False
        editable = node.queryEditableText()
        return bool(editable.setTextContents(str(text)))
    except Exception:
        return False


def focus_element(element):
    node = _node_for(element)
    if node is None:
        return False
    try:
        return bool(node.queryComponent().grabFocus())
    except Exception:
        return False
