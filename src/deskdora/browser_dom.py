"""Browser DOM control through Playwright or a local CDP endpoint.

The desktop agent reads native apps through the accessibility
tree. Inside a browser that tree is thin, so this module reads the
page DOM instead and distils it to the interactive elements a
planner can act on, each with a stable id that survives across
snapshots of the same page.

Two limits are deliberate. First, there is no general evaluate:
the only scripts run in the page are the fixed ones in this file,
so a plan can never turn into arbitrary page code. Second, clicks
and typing go through the same ConfirmationGate as desktop steps,
and password fields are refused outright, credentials are typed
by the person, not the agent.

Playwright is an optional dependency. When it is not installed,
or no browser can launch, every entry point raises
BrowserUnavailable with the reason instead of pretending.
"""
from __future__ import annotations

import hashlib
import re
import time
from dataclasses import asdict, dataclass
from urllib.parse import urlparse

from . import safety


class BrowserUnavailable(RuntimeError):
    """Playwright, a browser binary, or the CDP endpoint cannot be
    used right now. The message says which and why."""


@dataclass
class DomElement:
    id: str
    tag: str
    role: str
    name: str = ""
    input_type: str = ""
    href: str = ""
    x: int = 0
    y: int = 0
    w: int = 0
    h: int = 0
    enabled: bool = True

    @property
    def center(self):
        return (self.x + self.w // 2, self.y + self.h // 2)

    def to_dict(self):
        d = asdict(self)
        d["center"] = list(self.center)
        return d


def playwright_status(loader=None):
    try:
        _load_playwright(loader)
    except BrowserUnavailable as exc:
        return {"available": False, "detail": str(exc)}
    return {"available": True,
            "detail": "Playwright is installed; DOM control runs "
                      "against a local browser."}


def _load_playwright(loader=None):
    if loader is not None:
        try:
            return loader()
        except ImportError as exc:
            raise BrowserUnavailable(
                f"playwright is not installed: {exc}") from exc
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise BrowserUnavailable(
            "playwright is not installed, so browser DOM control "
            "is unavailable. Install playwright and a browser "
            "build to enable it.") from exc
    return sync_playwright


# ------------------------------------------------------------- distilling

_ROLE_BY_TAG = {
    "a": "link", "button": "button", "select": "combo box",
    "textarea": "text", "input": "text",
}
_INPUT_ROLES = {
    "button": "button", "submit": "button", "reset": "button",
    "checkbox": "check box", "radio": "radio button",
    "range": "slider", "password": "password text",
    "search": "text", "email": "text", "tel": "text",
    "url": "text", "number": "spin button",
}
_WS = re.compile(r"\s+")


def _clean(text, cap=120):
    return _WS.sub(" ", str(text or "")).strip()[:cap]


def _stable_id(tag, role, name, input_type, href, occurrence):
    basis = "|".join([tag, role, name.lower(), input_type,
                      urlparse(href).path if href else ""])
    digest = hashlib.sha1(basis.encode("utf-8")).hexdigest()[:10]
    return f"el-{digest}-{occurrence}"


def distill_dom(raw_elements, limit=200):
    """Turn raw element dicts from the page into DomElements.

    Invisible and zero-size elements are dropped. Ids are derived
    from tag, role, name and link target, with an occurrence
    suffix for duplicates, so the same element keeps the same id
    across snapshots while the page structure holds."""
    seen = {}
    out = []
    rows = []
    for raw in raw_elements or ():
        if not isinstance(raw, dict):
            continue
        try:
            w = int(raw.get("w") or 0)
            h = int(raw.get("h") or 0)
            x = int(raw.get("x") or 0)
            y = int(raw.get("y") or 0)
        except (TypeError, ValueError):
            continue
        if w <= 0 or h <= 0 or raw.get("visible") is False:
            continue
        tag = _clean(raw.get("tag"), 30).lower()
        input_type = _clean(raw.get("type"), 30).lower() \
            if tag == "input" else ""
        role = _clean(raw.get("role"), 40).lower()
        # Password fields are excluded entirely: not listed, not
        # named, not numbered. The person types their own password.
        if input_type == "password" or role in (
                "password text", "password", "secure text field"):
            continue
        if not role:
            role = _INPUT_ROLES.get(input_type) or \
                _ROLE_BY_TAG.get(tag, tag or "element")
        name = _clean(raw.get("name"))
        href = _clean(raw.get("href"), 300)
        rows.append((y, x, tag, role, name, input_type, href, w, h,
                     raw.get("enabled") is not False))
    rows.sort(key=lambda r: (r[0], r[1]))
    for y, x, tag, role, name, input_type, href, w, h, enabled in rows:
        key = (tag, role, name.lower(), input_type,
               urlparse(href).path if href else "")
        occurrence = seen.get(key, 0)
        seen[key] = occurrence + 1
        out.append(DomElement(
            id=_stable_id(tag, role, name, input_type, href, occurrence),
            tag=tag, role=role, name=name, input_type=input_type,
            href=href, x=x, y=y, w=w, h=h, enabled=enabled))
        if len(out) >= limit:
            break
    return out


def summarize_mutations(raw_mutations):
    """Collapse raw mutation records into counts by kind and target,
    so a step result says what changed without flooding the log."""
    counts = {}
    for mut in raw_mutations or ():
        if not isinstance(mut, dict):
            continue
        kind = _clean(mut.get("type"), 30) or "change"
        target = _clean(mut.get("target"), 60)
        key = (kind, target)
        counts[key] = counts.get(key, 0) + 1
    return [{"type": kind, "target": target, "count": n}
            for (kind, target), n in sorted(counts.items())]


# Fixed page scripts. These are the only code this module runs in a
# page; there is deliberately no way for a caller to supply its own.
_DISTILL_JS = """
() => {
  const selector = 'a[href], button, input, select, textarea, ' +
    '[role="button"], [role="link"], [role="checkbox"], ' +
    '[role="radio"], [role="tab"], [role="menuitem"], ' +
    '[contenteditable="true"]';
  const out = [];
  for (const el of document.querySelectorAll(selector)) {
    // Password fields are never read: no name, no label, no rect.
    if ((el.getAttribute('type') || '').toLowerCase() === 'password') {
      continue;
    }
    const rect = el.getBoundingClientRect();
    const style = window.getComputedStyle(el);
    const visible = rect.width > 0 && rect.height > 0 &&
      style.visibility !== 'hidden' && style.display !== 'none';
    if (!visible) continue;
    let name = el.getAttribute('aria-label') || '';
    if (!name && el.labels && el.labels.length) {
      name = el.labels[0].innerText || '';
    }
    if (!name) name = el.innerText || '';
    if (!name) name = el.getAttribute('placeholder') ||
      el.getAttribute('title') || el.getAttribute('alt') || '';
    if (!name && (el.type === 'submit' || el.type === 'button')) {
      name = el.value || '';
    }
    out.push({
      tag: el.tagName.toLowerCase(),
      role: el.getAttribute('role') || '',
      name: name,
      type: el.getAttribute('type') || '',
      href: el.href || '',
      x: Math.round(rect.x), y: Math.round(rect.y),
      w: Math.round(rect.width), h: Math.round(rect.height),
      visible: true,
      enabled: !el.disabled && el.getAttribute('aria-disabled') !== 'true'
    });
    if (out.length >= 600) break;
  }
  return out;
}
"""

_INSTALL_MUTATIONS_JS = """
() => {
  if (window.__deskdoraMutations) return true;
  window.__deskdoraMutations = [];
  const describe = (node) => {
    if (!node || node.nodeType !== 1) return 'text';
    let label = node.tagName.toLowerCase();
    if (node.id) label += '#' + node.id;
    return label;
  };
  const observer = new MutationObserver((records) => {
    for (const record of records) {
      window.__deskdoraMutations.push({
        type: record.type,
        target: describe(record.target),
        attribute: record.attributeName || ''
      });
      if (window.__deskdoraMutations.length > 400) {
        window.__deskdoraMutations.splice(0, 200);
      }
    }
  });
  observer.observe(document.documentElement, {
    childList: true, subtree: true, attributes: true,
    characterData: true
  });
  return true;
}
"""

_DRAIN_MUTATIONS_JS = """
() => {
  const records = window.__deskdoraMutations || [];
  window.__deskdoraMutations = [];
  return records;
}
"""

_ALLOWED_SCHEMES = {"http", "https", "file", "data", "about"}


def _check_url(url):
    scheme = urlparse(url or "").scheme.lower()
    if scheme not in _ALLOWED_SCHEMES:
        raise ValueError(
            f"refusing to open {scheme or 'schemeless'} URL; "
            "http, https, file and data pages only")
    return url


def _check_cdp_url(url):
    parsed = urlparse(url or "")
    if parsed.scheme not in ("http", "https") or \
            parsed.hostname not in ("127.0.0.1", "localhost", "::1"):
        raise ValueError(
            "CDP endpoint must be on this machine "
            "(http://127.0.0.1:port), remote debugging endpoints "
            "are not connected to")
    return url


class BrowserSession:
    """One local browser page, read and driven through the DOM.

    Use as a context manager, or call start() and close(). With
    cdp_url set, attaches to a Chromium already running on this
    machine with remote debugging instead of launching one."""

    def __init__(self, headless=True, cdp_url=None, loader=None,
                 viewport=(1280, 800), executable_path=None):
        self.headless = headless
        self.cdp_url = _check_cdp_url(cdp_url) if cdp_url else None
        self._loader = loader
        # Point at a Chromium already on the machine instead of the
        # build Playwright manages.
        self.executable_path = executable_path
        self.viewport = viewport
        self._playwright = None
        self._browser = None
        self._page = None
        self._owns_browser = True

    def __enter__(self):
        return self.start()

    def __exit__(self, *exc):
        self.close()
        return False

    def start(self):
        if self._page is not None:
            return self
        sync_playwright = _load_playwright(self._loader)
        try:
            self._playwright = sync_playwright().start()
            if self.cdp_url:
                self._browser = self._playwright.chromium \
                    .connect_over_cdp(self.cdp_url)
                self._owns_browser = False
                contexts = self._browser.contexts
                context = contexts[0] if contexts else \
                    self._browser.new_context()
                pages = context.pages
                self._page = pages[0] if pages else context.new_page()
            else:
                launch_kwargs = {"headless": self.headless}
                if self.executable_path:
                    launch_kwargs["executable_path"] = \
                        self.executable_path
                self._browser = self._playwright.chromium.launch(
                    **launch_kwargs)
                context = self._browser.new_context(viewport={
                    "width": self.viewport[0],
                    "height": self.viewport[1]})
                self._page = context.new_page()
        except BrowserUnavailable:
            self.close()
            raise
        except Exception as exc:
            self.close()
            raise BrowserUnavailable(
                f"browser could not start: {exc}") from exc
        return self

    def close(self):
        try:
            if self._browser is not None and self._owns_browser:
                self._browser.close()
        except Exception:
            pass
        try:
            if self._playwright is not None:
                self._playwright.stop()
        except Exception:
            pass
        self._browser = None
        self._page = None
        self._playwright = None

    def _require_page(self):
        if self._page is None:
            raise BrowserUnavailable(
                "browser session is not started; call start() first")
        return self._page

    def goto(self, url, timeout_ms=30000, gate=None):
        """Open a page. With a gate, navigation confirms first,
        exactly like a browser click: leaving for a new page is an
        action, not a read. A declined gate navigates nowhere and
        returns a declined result. Callers that drive the browser
        on the user's behalf pass the real ConfirmationGate."""
        page = self._require_page()
        _check_url(url)
        if gate is not None:
            step = {"action": "browser_goto", "url": url}
            if not gate.check(step, f"Open {url} in the browser",
                              requires_confirmation=True):
                return {"ok": False, "declined": True, "url": page.url}
        page.goto(url, timeout=timeout_ms)
        page.evaluate(_INSTALL_MUTATIONS_JS)
        return self.snapshot()

    def snapshot(self):
        """Current page as distilled elements plus any DOM changes
        recorded since the last snapshot or action."""
        page = self._require_page()
        page.evaluate(_INSTALL_MUTATIONS_JS)
        raw = page.evaluate(_DISTILL_JS)
        mutations = page.evaluate(_DRAIN_MUTATIONS_JS)
        return {
            "url": page.url,
            "title": page.title(),
            "elements": [el.to_dict() for el in distill_dom(raw)],
            "mutations": summarize_mutations(mutations),
            "taken_at": time.time(),
        }

    def _find(self, element_id):
        page = self._require_page()
        raw = page.evaluate(_DISTILL_JS)
        for element in distill_dom(raw):
            if element.id == element_id:
                return element
        raise LookupError(
            f"element {element_id} is no longer on the page; "
            "take a fresh snapshot")

    def _scroll_into_view(self, element):
        """Wheel the page until the element centre is inside the
        viewport, re-finding it by stable id after each scroll.
        Coordinates in a snapshot are viewport-relative, so a
        below-the-fold element cannot be clicked where it was
        first seen."""
        page = self._require_page()
        viewport = page.viewport_size or {"width": 1280, "height": 800}
        for _ in range(6):
            cx, cy = element.center
            if 0 <= cx < viewport["width"] and \
                    0 <= cy < viewport["height"]:
                return element
            page.mouse.wheel(0, cy - viewport["height"] // 2)
            page.wait_for_timeout(120)
            element = self._find(element.id)
        return element

    def click_proposal(self, element):
        """A plan step for clicking this element, so the safety
        layer classifies it by name exactly like a desktop click.
        Money, send and delete names confirm; so does an unnamed
        element, which cannot prove itself safe."""
        step = {"action": "click",
                "target": {"role": element.role,
                           "name_contains": element.name},
                "browser_element": element.id}
        return step

    def click(self, element_id, gate):
        """Click an element by stable id, after the gate approves.
        Returns the step result with mutation summary, or a
        declined result when confirmation was refused."""
        page = self._require_page()
        element = self._find(element_id)
        if not element.enabled:
            raise LookupError(f"'{element.name}' is disabled")
        step = self.click_proposal(element)
        description = f"Click '{element.name or element.role}' " \
                      f"in the browser"
        if not gate.check(step, description):
            return {"ok": False, "declined": True, "element": element.id}
        element = self._scroll_into_view(element)
        page.evaluate(_INSTALL_MUTATIONS_JS)
        page.evaluate(_DRAIN_MUTATIONS_JS)
        cx, cy = element.center
        page.mouse.click(cx, cy)
        page.wait_for_timeout(200)
        return self._result(element)

    def type_text(self, element_id, text, gate):
        """Type into a field by stable id, after the gate approves.
        Password fields are refused before the gate is consulted."""
        page = self._require_page()
        element = self._find(element_id)
        if element.input_type == "password" or \
                element.role == "password text":
            raise ValueError(
                "DeskDora does not type into password fields; "
                "enter the password yourself")
        step = {"action": "type", "text": text,
                "target": {"role": element.role,
                           "name_contains": element.name},
                "browser_element": element.id}
        # A type step into a named field is classified by the same
        # rules as the desktop; the gate decides.
        assert safety.classify_step(step) in ("safe", "destructive")
        description = f"Type into '{element.name or element.role}' " \
                      "in the browser"
        if not gate.check(step, description):
            return {"ok": False, "declined": True, "element": element.id}
        element = self._scroll_into_view(element)
        page.evaluate(_INSTALL_MUTATIONS_JS)
        page.evaluate(_DRAIN_MUTATIONS_JS)
        cx, cy = element.center
        page.mouse.click(cx, cy)
        page.keyboard.type(text)
        page.wait_for_timeout(200)
        return self._result(element)

    def _result(self, element):
        page = self._require_page()
        mutations = page.evaluate(_DRAIN_MUTATIONS_JS)
        raw = page.evaluate(_DISTILL_JS)
        return {
            "ok": True,
            "declined": False,
            "element": element.id,
            "url": page.url,
            "title": page.title(),
            "mutations": summarize_mutations(mutations),
            "elements": [el.to_dict() for el in distill_dom(raw)],
        }
