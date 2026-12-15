"""Gap build part A: vision grounding, browser DOM, platform drivers.

The live browser test runs a real headless Chromium against a data
URL page when Playwright is installed, and skips with a reason
when it is not. Everything else is pure or driven by fakes at the
subprocess boundary, which is where tesseract and adb live.
"""
import shutil
import struct
import subprocess
import urllib.parse
import zlib

import pytest

from deskdora import browser_dom, safety, vision
from deskdora.drivers import (CapabilityError, available_drivers,
                              detect_driver_id, get_driver)
from deskdora.drivers.android import (AndroidDriver, escape_input_text,
                                      key_event_for, parse_bounds,
                                      parse_focused_package,
                                      parse_hierarchy)
from deskdora.drivers.base import ALL_METHODS, DesktopDriver
from deskdora.drivers.macos import MacOSDriver
from deskdora.drivers.macos import parse_combo as macos_combo
from deskdora.drivers.macos import role_for_ax
from deskdora.drivers.windows import WindowsDriver
from deskdora.drivers.windows import parse_combo as windows_combo
from deskdora.drivers.windows import role_for_control_type, vk_for_key
from deskdora.perception import Element

TSV = (
    "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\t"
    "left\ttop\twidth\theight\tconf\ttext\n"
    "1\t1\t0\t0\t0\t0\t0\t0\t800\t600\t-1\t\n"
    "5\t1\t1\t1\t1\t1\t110\t108\t40\t16\t96\tSave\n"
    "5\t1\t1\t1\t2\t1\t300\t200\t60\t18\t91\tExport\n"
    "5\t1\t1\t1\t2\t2\t366\t200\t50\t18\t88\treport\n"
    "5\t1\t1\t1\t3\t1\t10\t400\t30\t12\t12\tnoise\n"
)


def write_png(path, width=64, height=48):
    def chunk(kind, data):
        body = kind + data
        return (struct.pack(">I", len(data)) + body
                + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF))
    raw = b"".join(b"\x00" + b"\x30\x60\x90" * width
                   for _ in range(height))
    png = (b"\x89PNG\r\n\x1a\n"
           + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height,
                                        8, 2, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress(raw))
           + chunk(b"IEND", b""))
    path.write_bytes(png)
    return path


# ---------------------------------------------------------------- vision

def test_parse_tsv_and_text_map():
    words = vision.parse_tesseract_tsv(TSV)
    assert [w.text for w in words] == ["Save", "Export", "report",
                                       "noise"]
    assert words[0].center == (130, 116)
    text_map = vision.screenshot_text_map(words)
    assert text_map["plain_text"].splitlines()[1] == "Export report"
    assert text_map["word_count"] == 4


def test_run_ocr_missing_tesseract_is_honest(tmp_path):
    image = write_png(tmp_path / "shot.png")
    with pytest.raises(vision.VisionUnavailable, match="tesseract"):
        vision.run_ocr(str(image), tesseract_bin="/no/such/tesseract")
    status = vision.ocr_status("/no/such/tesseract")
    assert status["available"] is False


def test_run_ocr_uses_argv_and_parses(tmp_path):
    image = write_png(tmp_path / "shot.png")
    calls = []

    def fake_runner(argv, **kwargs):
        calls.append(argv)
        assert kwargs.get("shell") is not True
        return subprocess.CompletedProcess(argv, 0, stdout=TSV,
                                           stderr="")

    words = vision.run_ocr(str(image), tesseract_bin="/bin/true",
                           runner=fake_runner)
    assert words[1].text == "Export"
    assert calls[0][1:] == [str(image), "stdout", "--psm", "6",
                            "-l", "eng", "tsv"]
    with pytest.raises(ValueError):
        vision.run_ocr(str(image), lang="eng; rm -rf",
                       tesseract_bin="/bin/true", runner=fake_runner)


def test_marks_merge_atspi_first_and_skip_duplicates():
    button = Element(idx=0, app="editor", window="Doc",
                     role="push button", name="Save",
                     x=100, y=100, w=80, h=32)
    words = vision.parse_tesseract_tsv(TSV)
    marks = vision.build_marks([button], words)
    labels = [(m.number, m.source, m.label) for m in marks]
    # OCR "Save" sits inside the known button, low-confidence
    # "noise" is filtered, "Export report" fills the gap.
    assert labels == [(1, "atspi", "Save"), (2, "ocr", "Export report")]
    assert "[2] text 'Export report'" in vision.marks_summary(marks)


def test_propose_click_always_needs_confirmation():
    marks = vision.build_marks(
        [], vision.parse_tesseract_tsv(TSV), granularity="word")
    step = vision.propose_click_for_text(marks, "Export")
    assert step["action"] == "click_at"
    assert (step["x"], step["y"]) == (330, 209)
    assert safety.classify_step(step) == "destructive"
    with pytest.raises(LookupError):
        vision.propose_click_for_text(marks, "Missing")

    clicked = []
    deny = safety.ConfirmationGate(safety.deny_all)
    assert vision.execute_proposed_click(
        step, deny, lambda x, y: clicked.append((x, y))) is False
    assert clicked == []
    approve = safety.ConfirmationGate(safety.approve_all)
    assert vision.execute_proposed_click(
        step, approve, lambda x, y: clicked.append((x, y))) is True
    assert clicked == [(330, 209)]
    assert approve.history and approve.history[0]["approved"] is True


def test_ambiguous_text_refuses_to_guess():
    words = [vision.OcrWord("Open", 0, 0, 40, 16, 95, line=1),
             vision.OcrWord("Open", 0, 100, 40, 16, 95, line=2)]
    marks = vision.build_marks([], words)
    with pytest.raises(LookupError, match="more than one"):
        vision.propose_click_for_text(marks, "Open")


def test_zoom_crop_clamps_and_maps_back():
    crop = vision.zoom_crop_around(10, 590, 800, 600,
                                   crop_w=480, crop_h=320, scale=2.0)
    assert (crop.x, crop.y, crop.w, crop.h) == (0, 280, 480, 320)
    assert crop.screen_point(*crop.crop_point(200, 400)) == (200, 400)


@pytest.mark.skipif(not (shutil.which("ffmpeg")
                         or shutil.which("convert")),
                    reason="crop needs ffmpeg or Pillow on this machine")
def test_crop_image_and_zoomed_ocr_coordinates(tmp_path):
    image = write_png(tmp_path / "shot.png", 64, 48)
    crop = vision.ZoomCrop(x=8, y=8, w=32, h=24, image_w=64,
                           image_h=48, scale=2.0)
    out = tmp_path / "crop.png"
    try:
        vision.crop_image(str(image), str(out), crop)
    except vision.VisionUnavailable:
        pytest.skip("no Pillow or ffmpeg available to crop")
    assert out.is_file() and out.stat().st_size > 0

    def fake_runner(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 0, stdout=TSV,
                                           stderr="")

    words = vision.ocr_zoomed(str(image), crop, str(out),
                              tesseract_bin="/bin/true",
                              runner=fake_runner)
    # "Save" was at 110,108 in the enlarged crop; back in screen
    # coordinates that is crop origin plus half the offset.
    assert (words[0].x, words[0].y) == (8 + 55, 8 + 54)


# ---------------------------------------------------------------- browser

def test_distill_dom_stable_ids_and_filtering():
    raw = [
        {"tag": "button", "name": "Save", "x": 10, "y": 50, "w": 80,
         "h": 30, "visible": True, "enabled": True},
        {"tag": "button", "name": "Save", "x": 10, "y": 90, "w": 80,
         "h": 30, "visible": True, "enabled": True},
        {"tag": "input", "type": "password", "name": "Password",
         "x": 10, "y": 10, "w": 160, "h": 28, "visible": True},
        {"tag": "a", "name": "Hidden", "href": "https://x.test/a",
         "x": 0, "y": 0, "w": 0, "h": 0, "visible": False},
        "junk",
    ]
    elements = browser_dom.distill_dom(raw)
    assert [el.name for el in elements] == ["Password", "Save", "Save"]
    assert elements[0].role == "password text"
    assert elements[1].id != elements[2].id
    again = browser_dom.distill_dom(raw)
    assert [el.id for el in again] == [el.id for el in elements]


def test_browser_unavailable_and_url_guards():
    def missing():
        raise ImportError("no playwright here")

    session = browser_dom.BrowserSession(loader=missing)
    with pytest.raises(browser_dom.BrowserUnavailable,
                       match="not installed"):
        session.start()
    assert browser_dom.playwright_status(missing)["available"] is False
    with pytest.raises(ValueError):
        browser_dom.BrowserSession(cdp_url="http://example.com:9222")
    with pytest.raises(ValueError):
        browser_dom._check_url("javascript:alert(1)")
    assert not hasattr(browser_dom.BrowserSession, "evaluate")


def test_summarize_mutations():
    summary = browser_dom.summarize_mutations([
        {"type": "childList", "target": "div#app"},
        {"type": "childList", "target": "div#app"},
        {"type": "attributes", "target": "button"},
        "junk",
    ])
    assert {"type": "childList", "target": "div#app", "count": 2} \
        in summary


PAGE = """<!doctype html><title>Checkout test</title>
<label for="name">Your name</label>
<input id="name" type="text">
<label for="pw">Password</label>
<input id="pw" type="password">
<button id="save" onclick="document.getElementById('out')
  .textContent='Saved'">Save</button>
<button id="pay">Pay now</button>
<div id="out"></div>
<div style="height:2000px"></div>
<button id="deep" onclick="document.getElementById('out')
  .textContent='Deep'">Deep button</button>"""


def _cached_chromium():
    import glob
    import os
    patterns = [
        "~/.cache/ms-playwright/chromium-*/chrome-linux*/chrome",
        "~/.cache/ms-playwright/chromium_headless_shell-*/"
        "chrome-headless-shell-linux*/chrome-headless-shell",
    ]
    found = []
    for pattern in patterns:
        found += glob.glob(os.path.expanduser(pattern))
    return sorted(found)[-1] if found else None


def test_browser_dom_live_round_trip():
    pytest.importorskip("playwright.sync_api",
                        reason="playwright is not installed")
    url = "data:text/html," + urllib.parse.quote(PAGE)
    session = browser_dom.BrowserSession(headless=True)
    try:
        session.start()
    except browser_dom.BrowserUnavailable:
        # The managed browser build may not be downloaded while a
        # Chromium from another install sits in the cache.
        cached = _cached_chromium()
        if not cached:
            pytest.skip("no Chromium build available for Playwright")
        session = browser_dom.BrowserSession(
            headless=True, executable_path=cached).start()
    with session:
        snap = session.goto(url)
        by_name = {el["name"]: el for el in snap["elements"]}
        assert {"Your name", "Password", "Save", "Pay now"} \
            <= set(by_name)
        assert snap["title"] == "Checkout test"

        approve = safety.ConfirmationGate(safety.approve_all)
        result = session.type_text(by_name["Your name"]["id"],
                                   "Ada", approve)
        assert result["ok"] is True

        with pytest.raises(ValueError, match="password"):
            session.type_text(by_name["Password"]["id"], "secret",
                              approve)

        result = session.click(by_name["Save"]["id"], approve)
        assert result["ok"] is True
        assert result["mutations"], "click should report DOM changes"

        # A money button reaches the gate and a refusal clicks
        # nothing.
        deny = safety.ConfirmationGate(safety.deny_all)
        refused = session.click(by_name["Pay now"]["id"], deny)
        assert refused == {"ok": False, "declined": True,
                           "element": by_name["Pay now"]["id"]}
        assert deny.history[0]["approved"] is False

        deep = session.click(by_name["Deep button"]["id"], approve)
        assert deep["ok"] is True
        assert deep["mutations"]


# ---------------------------------------------------------------- drivers

def test_registry_detects_each_platform(monkeypatch):
    monkeypatch.delenv("DESKDORA_DRIVER", raising=False)
    monkeypatch.delenv("XDG_SESSION_TYPE", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    assert detect_driver_id("win32") == "windows"
    assert detect_driver_id("darwin") == "macos"
    assert detect_driver_id("linux") == "linux-x11"
    monkeypatch.setenv("DESKDORA_DRIVER", "android")
    assert detect_driver_id("linux") == "android"


@pytest.mark.parametrize("driver_id", ["windows", "macos", "android"])
def test_new_drivers_conform_and_report_honestly(driver_id):
    driver = get_driver(driver_id)
    assert isinstance(driver, DesktopDriver)
    caps = driver.capabilities()
    assert set(caps["implemented"]) <= set(ALL_METHODS)
    for method in caps["implemented"]:
        assert callable(getattr(driver, method)), method
    assert caps["verified_on_hardware"] is False
    assert caps["hardware_note"]


def test_windows_driver_off_platform_and_helpers():
    driver = WindowsDriver(platform_name="linux")
    for call in (driver.observe, lambda: driver.click(1, 1),
                 lambda: driver.type_text("hi"),
                 lambda: driver.launch("notepad")):
        with pytest.raises(CapabilityError, match="needs Windows"):
            call()
    assert driver.active_window_title() == ""
    assert driver.activate_window("x") is False
    assert role_for_control_type(50000) == "button"
    assert vk_for_key("return") == 0x0D
    assert windows_combo("ctrl+s") == [0x11, ord("S")]
    with pytest.raises(CapabilityError):
        windows_combo("ctrl+banana")


def test_macos_driver_off_platform_and_helpers():
    driver = MacOSDriver(platform_name="linux")
    for call in (driver.observe, lambda: driver.click(1, 1),
                 lambda: driver.key("cmd+s"),
                 lambda: driver.read_clipboard()):
        with pytest.raises(CapabilityError, match="needs macOS"):
            call()
    assert driver.active_window_title() == ""
    assert role_for_ax("AXSecureTextField") == "password text"
    flags, code = macos_combo("cmd+shift+s")
    assert code == 1 and flags == 0x00100000 | 0x00020000
    with pytest.raises(CapabilityError):
        macos_combo("cmd+banana")


HIERARCHY = """<?xml version="1.0" encoding="UTF-8"?>
<hierarchy rotation="0">
 <node class="android.widget.FrameLayout" package="com.example.app"
       bounds="[0,0][1080,2400]" clickable="false">
  <node class="android.widget.Button" package="com.example.app"
        text="Save" bounds="[100,200][500,320]" clickable="true"
        enabled="true"/>
  <node class="android.widget.EditText" package="com.example.app"
        text="" content-desc="Your name" bounds="[100,400][900,520]"
        clickable="true" enabled="true" focused="true"/>
  <node class="android.widget.EditText" package="com.example.app"
        text="" content-desc="Password" password="true"
        bounds="[100,560][900,680]" clickable="true" enabled="true"/>
 </node>
</hierarchy>"""


def test_android_parsing_helpers():
    assert parse_bounds("[100,200][500,320]") == (100, 200, 400, 120)
    assert parse_bounds("junk") is None
    obs = parse_hierarchy(HIERARCHY)
    assert [el.name for el in obs.elements] == ["Save", "Your name",
                                                "Password"]
    assert obs.elements[0].center == (300, 260)
    assert obs.elements[2].role == "password text"
    assert escape_input_text("a b'c$d") == "a%sb\\'c\\$d"
    assert key_event_for("enter") == "KEYCODE_ENTER"
    with pytest.raises(CapabilityError):
        key_event_for("ctrl+s")
    assert parse_focused_package(
        "mCurrentFocus=Window{abc u0 com.example.app/.Main}") \
        == "com.example.app"


class FakeAdb:
    def __init__(self, devices=("emulator-5554",)):
        self.calls = []
        self.devices = devices

    def __call__(self, argv, **kwargs):
        self.calls.append(argv)
        args = argv[1:]
        if args[:1] == ["devices"]:
            body = "List of devices attached\n" + "".join(
                f"{d}\tdevice\n" for d in self.devices)
            return subprocess.CompletedProcess(argv, 0, stdout=body,
                                               stderr="")
        if "uiautomator" in args:
            return subprocess.CompletedProcess(
                argv, 0,
                stdout="UI hierchary dumped to: "
                       "/sdcard/deskdora-hierarchy.xml\n",
                stderr="")
        if "cat" in args:
            return subprocess.CompletedProcess(argv, 0,
                                               stdout=HIERARCHY,
                                               stderr="")
        if "screencap" in args:
            return subprocess.CompletedProcess(argv, 0,
                                               stdout=b"\x89PNG-fake",
                                               stderr=b"")
        return subprocess.CompletedProcess(
            argv, 0, stdout=b"" if kwargs.get("text") is False else "",
            stderr=b"" if kwargs.get("text") is False else "")


def test_android_driver_through_fake_adb(tmp_path):
    fake = FakeAdb()
    driver = AndroidDriver(adb_path="/fake/adb", runner=fake)
    obs = driver.observe()
    assert obs.elements[0].name == "Save"
    driver.click(300, 260)
    assert fake.calls[-1][-4:] == ["input", "tap", "300", "260"]
    driver.type_text("Ada Lovelace")
    assert fake.calls[-1][-1] == "Ada%sLovelace"
    driver.launch("com.example.app")
    assert "monkey" in fake.calls[-1]
    with pytest.raises(ValueError):
        driver.launch("rm -rf /; reboot")
    shot = driver.screenshot(str(tmp_path / "phone.png"))
    assert (tmp_path / "phone.png").read_bytes() == b"\x89PNG-fake"
    assert shot.endswith("phone.png")
    # Clipboard is not claimed, and asking raises instead of
    # inventing a value.
    assert "read_clipboard" not in driver.implemented
    with pytest.raises(CapabilityError):
        driver.read_clipboard()


def test_android_driver_without_device_is_honest():
    driver = AndroidDriver(adb_path="/fake/adb",
                           runner=FakeAdb(devices=()))
    with pytest.raises(CapabilityError, match="no Android device"):
        driver.observe()
    missing = AndroidDriver(adb_path=None, runner=FakeAdb())
    missing._adb_path = None
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(shutil, "which", lambda name: None)
        with pytest.raises(CapabilityError, match="needs adb"):
            missing.click(1, 1)


def test_all_drivers_instantiate_without_a_session():
    for driver_id, cls in available_drivers().items():
        driver = cls()
        assert driver.id == driver_id
