"""GUIDE+MODES slice: guide drawings, modes, background, dry-run
and replay, takeover, Esc twice, push-to-talk, shortcut clash and
recorder, confirmation pill, buddy/label and the tray surface."""
import pytest

from deskdora import guide, hotkey, modes, overlay
from deskdora.guide import GuideBoard, GuideError


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


# ---------------------------------------------------------------- guide
def test_all_shapes_and_aliases():
    board = GuideBoard(screen=(1920, 1080), max_per_turn=50,
                       max_per_10s=50, max_on_screen=50)
    cases = [
        ("point", {"x": 10, "y": 10}),
        ("box", {"x": 10, "y": 10, "w": 50, "h": 40}),
        ("rect", {"x": 10, "y": 60, "w": 50, "h": 40}),
        ("highlight", {"x": 10, "y": 110, "w": 50, "h": 20}),
        ("highlighter", {"x": 10, "y": 140, "w": 50, "h": 20}),
        ("circle", {"cx": 100, "cy": 100, "r": 30}),
        ("ring", {"cx": 200, "cy": 100, "r": 30}),
        ("ellipse", {"cx": 300, "cy": 100, "rx": 40, "ry": 20}),
        ("oval", {"cx": 400, "cy": 100, "rx": 40, "ry": 20}),
        ("line", {"x1": 0, "y1": 200, "x2": 90, "y2": 240}),
        ("arrow", {"x1": 0, "y1": 260, "x2": 90, "y2": 300,
                   "straight": True}),
        ("stroke", {"points": [[0, 320], [40, 340], [80, 320]]}),
        ("polyline", {"points": [[0, 360], [40, 380]]}),
        ("pen", {"points": [[0, 400], [120, 400]]}),
        ("marker", {"x": 10, "y": 430, "w": 80, "h": 16}),
    ]
    shapes = [board.draw(shape, geom).shape for shape, geom in cases]
    assert shapes == ["point", "box", "box", "highlight",
                      "highlight", "circle", "circle", "ellipse",
                      "ellipse", "line", "arrow", "stroke",
                      "stroke", "pen", "marker"]
    badge = board.draw("badge", {"x": 50, "y": 500}, number=3)
    assert badge.number == 3 and badge.text == "3"
    assert board.draw("step", {"x": 90, "y": 500}, number=4).shape \
        == "badge"
    label = board.draw("label", {"x": 10, "y": 540},
                       text="Start here")
    card = board.draw("callout", {"x": 10, "y": 600},
                      text="This panel lists exports.")
    text = board.draw("text", {"x": 10, "y": 700}, text="Note")
    assert (label.shape, card.shape, text.shape) == \
        ("label", "card", "text")
    spec = board.render_spec()
    assert len(spec["drawings"]) == len(cases) + 5
    assert all(d["aria_label"] for d in spec["drawings"])


@pytest.mark.parametrize("shape,geom,opts,code", [
    ("badge", {"x": 1, "y": 1}, {"number": 0}, "bad_badge"),
    ("badge", {"x": 1, "y": 1}, {"number": 100}, "bad_badge"),
    ("label", {"x": 1, "y": 1}, {"text": "x" * 121},
     "text_too_long"),
    ("card", {"x": 1, "y": 1}, {"text": "x" * 601},
     "text_too_long"),
    ("text", {"x": 1, "y": 1}, {"text": "x" * 121},
     "text_too_long"),
    ("stroke", {"points": [[1, 1]]}, {}, "bad_points"),
    ("stroke", {"points": [[i, i] for i in range(49)]}, {},
     "bad_points"),
    ("box", {"x": 1, "y": 1, "w": 0, "h": 5}, {}, "bad_geometry"),
    ("circle", {"cx": 1, "cy": 1, "r": -2}, {}, "bad_geometry"),
    ("box", {"x": 1, "y": 1, "w": 5, "h": 5},
     {"width": 25}, "bad_width"),
    ("box", {"x": 1, "y": 1, "w": 5, "h": 5},
     {"width": 0}, "bad_width"),
    ("box", {"x": 1, "y": 1, "w": 5, "h": 5},
     {"speed": "ludicrous"}, "bad_speed"),
    ("box", {"x": 1, "y": 1, "w": 5, "h": 5},
     {"speed": 99}, "bad_speed"),
    ("box", {"x": 1, "y": 1, "w": 5, "h": 5},
     {"colour": "#2563eb10"}, "colour_too_faint"),
    ("box", {"x": 1, "y": 1, "w": 5, "h": 5},
     {"colour": "chartreuse-ish"}, "bad_colour"),
    ("box", {"x": 1, "y": 1, "w": 5, "h": 5},
     {"icon": "deskdora-logo"}, "brand_icon_refused"),
    ("box", {"x": 1, "y": 1, "w": 5, "h": 5},
     {"icon": "rocket"}, "unknown_icon"),
    ("squiggle", {"x": 1, "y": 1}, {}, "unknown_shape"),
])
def test_drawing_validation(shape, geom, opts, code):
    board = GuideBoard()
    with pytest.raises(GuideError) as exc:
        board.draw(shape, geom, **opts)
    assert exc.value.code == code


def test_colour_width_speed_icon_options():
    board = GuideBoard()
    d = board.draw("box", {"x": 0, "y": 0, "w": 10, "h": 10},
                   colour="#16a34a", width=24, speed="fast",
                   icon="check", keep=True)
    assert d.colour == (22, 163, 74, 1.0)
    assert d.width == 24 and d.speed == 2.0 and d.keep
    d2 = board.draw("pen", {"points": [[0, 0], [480, 0]]},
                    colour="blue", speed=0.5)
    assert d2.animation_seconds() == 4.0  # 480px at 240px/s, half pace


def test_limits_per_turn_rate_kept_onscreen_paused():
    clock = Clock()
    board = GuideBoard(max_per_turn=2, max_per_10s=4, max_kept=1,
                       max_on_screen=3, clock=clock)
    board.begin_turn(1)
    board.draw("point", {"x": 1, "y": 1}, keep=True)
    with pytest.raises(GuideError) as exc:
        board.draw("point", {"x": 2, "y": 2}, keep=True)
    assert exc.value.code == "drawing_limit"  # kept cap
    board.draw("point", {"x": 3, "y": 3})
    with pytest.raises(GuideError):
        board.draw("point", {"x": 4, "y": 4})  # per-turn cap
    board.begin_turn(2)
    board.draw("point", {"x": 5, "y": 5})
    with pytest.raises(GuideError):
        board.draw("point", {"x": 6, "y": 6})  # on-screen cap
    board.erase(rect=(0, 0, 10, 10))
    board.draw("point", {"x": 7, "y": 7})
    board.begin_turn(3)
    with pytest.raises(GuideError):
        board.draw("point", {"x": 8, "y": 8})  # 4 in 10s rate cap
    clock.now += 11
    board.draw("point", {"x": 9, "y": 9})
    board.set_paused(True)
    with pytest.raises(GuideError) as exc:
        board.draw("point", {"x": 10, "y": 10})
    assert exc.value.code == "drawing_paused"
    assert board.erase(rect=(0, 0, 100, 100))  # erase still works


def test_replace_by_id_and_erase_modes():
    board = GuideBoard()
    board.draw("box", {"x": 0, "y": 0, "w": 10, "h": 10},
               drawing_id="a")
    board.draw("label", {"x": 100, "y": 100}, text="moved",
               drawing_id="a")
    assert len(board.drawings) == 1
    assert board.drawings[0].shape == "label"
    board.draw("point", {"x": 500, "y": 500}, drawing_id="b")
    assert board.apply({"shape": "eraser", "id": "b"}) == \
        {"erased": ["b"]}
    assert board.erase(drawing_id="missing") == []
    assert board.erase(rect=(90, 90, 300, 100)) == ["a"]
    board.draw("point", {"x": 1, "y": 1}, keep=True,
               drawing_id="kept")
    board.draw("point", {"x": 2, "y": 2}, drawing_id="temp")
    assert board.clear(only_transient=True) == ["temp"]
    assert [d.id for d in board.drawings] == ["kept"]
    assert board.clear() == ["kept"]


def test_never_covers_password_field():
    board = GuideBoard(screen=(800, 600))
    board.set_password_rects([{"x": 100, "y": 100, "w": 200,
                               "h": 30}])
    with pytest.raises(GuideError) as exc:
        board.draw("box", {"x": 90, "y": 90, "w": 50, "h": 50})
    assert exc.value.code == "covers_password_field"
    with pytest.raises(GuideError):
        board.answer("Look here", rect={"x": 100, "y": 100,
                                        "w": 200, "h": 80})
    beside = board.draw("label", {"x": 320, "y": 100},
                        text="Password field")
    # Field appears under an existing drawing: drawing is removed.
    removed = board.set_password_rects([(320, 100, 200, 36)])
    assert removed == [beside.id]
    with pytest.raises(GuideError) as exc:
        board.draw("point", {"x": 900, "y": 10})
    assert exc.value.code == "off_screen"


@pytest.mark.parametrize("text", [
    "Type your password here",
    "Please share the one-time code",
    "What is your PIN?",
    "Enter the credit card number",
    "password: hunter2",
    "Use sk-1234567890abcdefghij",
])
def test_secret_asking_and_values_refused(text):
    board = GuideBoard()
    with pytest.raises(GuideError):
        board.draw("label", {"x": 0, "y": 0}, text=text)
    with pytest.raises(GuideError):
        board.answer(text)


def test_answer_card_links_inert():
    board = GuideBoard()
    card = board.answer(
        "See [the docs](https://example.com/x) or "
        "https://example.com/y and <a href='javascript:alert(1)'>"
        "this</a>. <b>Bold</b> stays words.")
    rendered = card.render()
    assert rendered["links_inert"] is True
    assert all(s["type"] == "text" and s["link"] is None
               for s in rendered["segments"])
    assert "the docs" in rendered["plain_text"]
    assert "javascript:" not in rendered["plain_text"]
    assert "<b>" not in rendered["plain_text"]
    assert rendered["can_copy"] and rendered["can_insert"]
    with pytest.raises(GuideError) as exc:
        board.answer("x" * 4001)
    assert exc.value.code == "text_too_long"


def test_guide_refuses_acting_verbs():
    board = GuideBoard()
    for verb in ("click", "type", "key", "launch", "scroll",
                 "teleport"):
        with pytest.raises(GuideError) as exc:
            guide.ensure_guide_verb(verb)
        assert exc.value.code == "acting_verb_refused"
        with pytest.raises(GuideError):
            board.apply({"verb": verb, "shape": "box", "x": 0,
                         "y": 0, "w": 5, "h": 5})
    out = board.apply({"verb": "draw", "shape": "rect", "x": 0,
                       "y": 0, "w": 5, "h": 5})
    assert out["drawing"]["shape"] == "box"


def test_anchors_follow_and_window_lifecycle():
    board = GuideBoard()
    board.draw("box", {"x": 10, "y": 10, "w": 40, "h": 20},
               drawing_id="el",
               anchor={"type": "element", "element_id": 7})
    board.draw("label", {"x": 10, "y": 50}, text="in window",
               drawing_id="win",
               anchor={"type": "window", "window_id": "w1"})
    moved = board.update_anchors({("element", 7): (110, 60, 40, 20)})
    assert moved == ["el"]
    assert board.drawings[0].bbox == (110, 60, 40, 20)
    assert board.on_window_event("w1", "minimised") == ["win"]
    assert board.on_window_event("w1", "restored") == []
    assert [d.id for d in board.drawings] == ["el"]


def test_hover_click_right_click():
    board = GuideBoard()
    board.draw("box", {"x": 0, "y": 0, "w": 100, "h": 50},
               drawing_id="under")
    board.draw("box", {"x": 10, "y": 10, "w": 100, "h": 50},
               drawing_id="over", keep=True)
    hover = board.hover(20, 20)
    assert hover["id"] == "over" and hover["show_close"]
    assert board.right_click(20, 20)["menu"] == [
        {"action": "erase", "label": "Erase"}]
    assert board.click(20, 20) == "over"  # user beats keep
    assert board.hover(500, 500) is None
    assert board.click(500, 500) is None


# ---------------------------------------------------------------- modes
def test_confirmation_cannot_be_switched_off():
    with pytest.raises(modes.ModeError):
        modes.ConfirmationPolicy(enabled=False)


def test_mode_gate_guide_drive_background():
    guide_gate = modes.ModeGate(mode="guide")
    assert guide_gate.authorize({"verb": "draw"})["status"] == "allow"
    refused = guide_gate.authorize({"verb": "click"})
    assert refused["status"] == "refused"

    drive = modes.ModeGate(mode="drive")
    assert drive.authorize({"verb": "scroll"})["status"] == "allow"
    risky = {"verb": "click", "target_name": "Delete file"}
    first = drive.authorize(risky)
    assert first["status"] == "needs_confirmation"
    assert drive.authorize(risky, confirmed=True)["status"] == \
        "needs_confirmation"
    assert drive.authorize(
        risky, confirmed=first["confirmation_token"])["status"] == \
        "allow"
    assert drive.authorize({"verb": "launch"})["status"] == \
        "needs_confirmation"
    assert drive.authorize({"verb": "frobnicate"})["status"] == \
        "refused"
    assert drive.authorize(
        {"verb": "type", "element_role": "password text"}
    )["status"] == "refused"

    app = {"pid": 42, "started_at": 100, "name": "Mail"}
    bg = modes.ModeGate(mode="background", bound_app=app,
                        background_capability={"available": True})
    assert bg.authorize(
        {"verb": "click_element", "target_name": "Inbox",
         "target_app": app})["status"] == "allow"
    assert bg.authorize({"verb": "click_at"})["status"] == "refused"
    assert bg.authorize({"verb": "type"})["status"] == "refused"
    other = {"pid": 43, "started_at": 100, "name": "Browser"}
    assert bg.authorize(
        {"verb": "click_element", "target_app": other}
    )["status"] == "refused"
    assert bg.authorize(
        {"verb": "click_element", "target_name": "Send",
         "target_app": app})["status"] == "needs_confirmation"
    with pytest.raises(modes.ModeError):
        modes.ModeGate(mode="drive").set_mode("background")


def test_background_capability_honest_fallbacks():
    for platform in ("windows", "macos", "linux"):
        cap = modes.background_capability(platform)
        assert cap["available"] and cap["mechanism"]
    assert not modes.background_capability(
        "linux", backend_present=False)["available"]
    no_stop = modes.background_capability(
        "linux", stop_monitor_present=False)
    assert not no_stop["available"] and "stop" in no_stop["reason"]
    assert not modes.background_capability("plan9")["available"]
    gate = modes.ModeGate(
        mode="background", bound_app={"pid": 1, "started_at": 1},
        background_capability=no_stop)
    decision = gate.authorize({"verb": "click_element"})
    assert decision["status"] == "refused"
    assert "Nothing was done in the foreground" in decision["reason"]


class FakeBackend:
    def __init__(self, identity, pointer=(10, 10), move=False):
        self._identity = identity
        self._pointer = pointer
        self.move = move
        self.performed = []

    def identity(self):
        return self._identity

    def pointer_position(self):
        return self._pointer

    def perform(self, request):
        self.performed.append(request)
        if self.move:
            self._pointer = (99, 99)
        return {"ok": True}


def test_background_session_identity_pointer_password():
    app = {"pid": 42, "started_at": 100, "name": "Mail"}
    backend = FakeBackend(app)
    session = modes.BackgroundSession(backend, app)
    out = session.perform({"verb": "press_element",
                           "target_name": "Inbox",
                           "target_app": app})
    assert out["status"] == "ok" and out["executed"]
    assert out["pointer_moved"] is False
    out = session.perform({"verb": "type_into_element",
                           "element_role": "password text",
                           "target_app": app})
    assert out["status"] == "refused" and not out["executed"]
    assert len(backend.performed) == 1

    restarted = FakeBackend({"pid": 77, "started_at": 200,
                             "name": "Mail"})
    session = modes.BackgroundSession(restarted, app)
    out = session.perform({"verb": "press_element",
                           "target_app": app})
    assert out["status"] == "refused" and session.paused
    assert restarted.performed == []

    moving = FakeBackend(app, move=True)
    session = modes.BackgroundSession(moving, app)
    out = session.perform({"verb": "press_element",
                           "target_name": "Inbox",
                           "target_app": app})
    assert out["pointer_moved"] is True and session.paused
    assert session.perform({"verb": "press_element"})["status"] == \
        "refused"
    session.resume()
    assert not session.paused


def test_dry_run_and_replay_execute_nothing():
    recorder = modes.DryRunRecorder()
    step = recorder.record({"verb": "click",
                            "target_name": "Pay now"}, now=10.0)
    assert step["status"] == "simulated"
    assert step["would_confirm"] is True
    assert step["executed"] is False
    recorder.record({"verb": "scroll"}, now=12.0)
    summary = recorder.summary()
    assert summary == {"steps": 2, "would_confirm": 1,
                       "refused": 0, "executed": 0,
                       "dry_run": True}

    replay = modes.replay_history([
        {"action": "click", "target": {"name_contains": "Send"},
         "at_seconds": 4},
        {"action": "type", "at_seconds": 8},
        {"action": "launch", "at_seconds": 12},
    ], speed=2.0)
    assert replay["executed"] == 0
    assert [s["replay_at_seconds"] for s in replay["timeline"]] == \
        [2.0, 4.0, 6.0]
    assert replay["summary"]["would_confirm"] == 2
    assert all(not s["executed"] for s in replay["timeline"])


def test_takeover_tolerance_and_explicit_resume():
    monitor = modes.TakeoverMonitor(tolerance_px=8)
    monitor.note_synthetic(100, 100)
    assert not monitor.feed_mouse(105, 100)["paused"]  # nudge
    assert not monitor.feed_mouse(100, 100, synthetic=True)["paused"]
    snap = monitor.feed_mouse(120, 100)
    assert snap["paused"] and "tolerance" in snap["reason"]
    # Moving back does not resume on its own.
    assert monitor.feed_mouse(100, 100)["paused"]
    monitor.resume(100, 100)
    assert monitor.feed_mouse(100, 100, button=True)["paused"]
    monitor.resume()
    assert monitor.feed_mouse(0, 0, wheel=True)["paused"]
    monitor.resume()
    assert monitor.feed_keyboard("a")["paused"]
    monitor.resume()
    assert not monitor.feed_keyboard("a", synthetic=True)["paused"]
    with pytest.raises(modes.ModeError):
        modes.TakeoverMonitor(tolerance_px=101)


def test_esc_twice_stop_controller():
    stop = modes.StopController(window_seconds=0.8)
    first = stop.press_escape(now=10.0)
    assert first["action"] == "dismiss"
    assert "clear_transient_drawings" in first["effects"]
    assert "cancel_confirmation" in first["effects"]
    second = stop.press_escape(now=10.5)
    assert second["action"] == "stop_all"
    assert "release_held_input" in second["effects"]
    assert stop.stopped
    stop.reset()
    stop.press_escape(now=20.0)
    stop.press_other_key()  # breaks the sequence
    assert stop.press_escape(now=20.3)["action"] == "dismiss"
    assert stop.press_escape(now=22.0)["action"] == "dismiss"  # slow


# --------------------------------------------------------------- hotkey
def test_canonical_combo_and_clash_registry():
    assert hotkey.canonical_combo("alt+ctrl+d") == "Ctrl+Alt+D"
    assert hotkey.canonical_combo("cmd+shift+space") == \
        "Shift+Super+Space"
    registry = hotkey.ShortcutRegistry(
        platform="windows",
        other_app_combos={"Ctrl+Alt+K": "OtherApp"})
    assert registry.register("summon", "Ctrl+Alt+D")["status"] == "ok"
    clash = registry.register("talk", "ctrl+alt+d")
    assert clash["status"] == "clash"
    assert clash["notice_action"] == "Change"
    system = registry.register("x", "Alt+Tab")
    assert system["status"] == "clash"
    assert system["conflicts"][0]["source"] == "system"
    other = registry.register("y", "Ctrl+Alt+K")
    assert other["conflicts"][0]["owner"] == "OtherApp"
    moved = registry.register("talk", "Ctrl+Alt+D",
                              allow_auto_move=True)
    assert moved["status"] == "moved"
    assert moved["combo"] != "Ctrl+Alt+D"
    assert "moved to" in moved["notice"]
    assert registry.bindings["talk"] == moved["combo"]
    refused = registry.register("anything", "Esc")
    assert refused["status"] == "refused"
    assert registry.register(hotkey.ESC_TWICE_ACTION,
                             "Ctrl+Alt+Q")["status"] == "refused"


def test_shortcut_recorder_refusals_with_reasons():
    registry = hotkey.ShortcutRegistry(platform="macos")
    registry.register("summon", "Ctrl+Alt+D")

    rec = hotkey.ShortcutRecorder(registry)
    assert rec.feed("Ctrl")["status"] == "recording"
    assert rec.feed("d", modifiers=["Alt"])["status"] == "refused"

    rec = hotkey.ShortcutRecorder(registry)
    bare = rec.feed("d")
    assert bare["status"] == "refused" and "modifier" in bare["reason"]

    rec = hotkey.ShortcutRecorder(registry)
    system = rec.feed("space", modifiers=["Cmd"])
    assert system["status"] == "refused"
    assert "operating system" in system["reason"]

    rec = hotkey.ShortcutRecorder(registry)
    assert rec.feed("Escape")["status"] == "refused"

    rec = hotkey.ShortcutRecorder(registry, for_action="talk")
    ok = rec.feed("space", modifiers=["Ctrl", "Alt"])
    assert ok == {"status": "ok", "combo": "Ctrl+Alt+Space",
                  "reason": None, "conflicts": []}
    rec = hotkey.ShortcutRecorder(registry)
    assert rec.cancel()["status"] == "cancelled"


def test_esc_twice_detector():
    detector = hotkey.EscTwiceDetector(window_seconds=0.8)
    assert detector.press_escape(now=0.0) == "first"
    assert detector.armed
    assert detector.press_escape(now=0.79) == "stop"
    assert not detector.armed
    assert detector.press_escape(now=5.0) == "first"
    assert detector.press_escape(now=6.0) == "first"  # too slow


def test_push_to_talk_state():
    clock = Clock()
    ptt = hotkey.PushToTalk(clock=clock, max_hold_seconds=30)
    assert ptt.snapshot()["mic_open"] is False
    snap = ptt.key_down()
    assert snap["state"] == "listening" and snap["mic_open"]
    assert ptt.key_down(repeat=True)["state"] == "listening"
    ptt.update_partial("open the")
    assert ptt.snapshot()["partial"] == "open the"
    snap = ptt.key_up()
    assert snap["state"] == "transcribing" and not snap["mic_open"]
    ptt.update_partial("late partial")
    assert ptt.snapshot()["partial"] == "open the"
    snap = ptt.finish_transcription("open the report")
    assert snap["state"] == "idle"
    assert snap["transcript"] == "open the report"

    ptt.key_down()
    clock.now += 31
    snap = ptt.tick()
    assert snap["state"] == "idle" and not snap["mic_open"]
    assert snap["cancel_reason"] == "hold_timeout"

    ptt.set_available(False, "No microphone found.")
    snap = ptt.key_down()
    assert snap["state"] == "error" and not snap["mic_open"]
    assert snap["unavailable_reason"] == "No microphone found."


# -------------------------------------------------------------- overlay
def test_confirmation_pill_countdown_hover_timeout_keyboard():
    clock = Clock()
    pill = overlay.ConfirmationPill(
        "Delete 3 files", countdown_seconds=10,
        cursor=(1900, 1000), screen=(1920, 1080), clock=clock)
    rendered = pill.render()
    assert rendered["timeout_means"] == "no"
    assert rendered["confirmation_mandatory"] is True
    assert rendered["rect"][0] + rendered["rect"][2] <= 1920
    clock.now += 4
    assert pill.remaining() == 6
    pill.hover_start()
    clock.now += 100  # reading time does not burn the countdown
    assert pill.tick()["state"] == "pending"
    assert pill.remaining() == 6
    pill.hover_end()
    clock.now += 6
    rendered = pill.tick()
    assert rendered["state"] == "denied"
    assert rendered["decided_by"] == "timeout"

    pill = overlay.ConfirmationPill("Send the email",
                                    detail="password: hunter2",
                                    clock=clock)
    assert "hunter2" not in pill.render()["detail"]
    assert pill.keyboard("x")["state"] == "pending"
    assert pill.keyboard("Return")["state"] == "approved"
    assert pill.keyboard("Escape")["state"] == "approved"

    pill = overlay.ConfirmationPill("Pay the invoice", clock=clock)
    assert pill.keyboard("Escape")["state"] == "denied"

    # A late approve cannot beat a countdown nobody ticked.
    pill = overlay.ConfirmationPill("Delete it",
                                    countdown_seconds=5,
                                    clock=clock)
    clock.now += 30
    rendered = pill.approve()
    assert rendered["state"] == "denied"
    assert rendered["decided_by"] == "timeout"
    with pytest.raises(ValueError):
        overlay.ConfirmationPill("x", countdown_seconds=1)


def test_buddy_and_label_state():
    clock = Clock()
    buddy = overlay.BuddyModel(x=0, y=0, clock=clock)
    buddy.cursor_moved(50, 50)
    assert (buddy.x, buddy.y) == (50, 50)
    buddy.fly_to(950, 50)
    buddy.tick(0.5)
    assert buddy.render()["flying"] is True
    buddy.tick(2.0)
    assert (buddy.x, buddy.y) == (950, 50)
    rendered = buddy.set_state("waiting")
    assert rendered["glyph"] == "hourglass"
    assert "Waiting for you" in rendered["announcements"]
    buddy.click_ripple(950, 50)
    assert buddy.render()["ripples"]
    buddy.say("This button sends the form.")
    assert buddy.render()["bubble"].startswith("This button")
    clock.now += 10
    assert buddy.render()["bubble"] is None
    assert buddy.set_state("error")["shaking"] is True
    assert buddy.set_state("done")["done_burst"] is True

    calm = overlay.BuddyModel(reduce_motion=True, clock=clock)
    calm.fly_to(300, 300)
    assert (calm.x, calm.y) == (300, 300)
    calm.set_state("error")
    assert calm.render()["shaking"] is False

    label = overlay.label_pill(state="working", mode="background",
                               recipient="Ollama on this computer",
                               running=True)
    assert label["stop"]["enabled"] is True
    assert label["sending_indicator"] == \
        "Sending to Ollama on this computer"
    assert overlay.label_pill()["sending_indicator"] == \
        "On this computer"


def test_tray_compact_surface_and_fallback():
    status = {"state": {"running": True},
              "progress": {"goal": "Tidy downloads",
                           "paused": False}}
    mac = overlay.compact_surface(
        status, recent_tasks=[{"title": "Old task",
                               "status": "done"}],
        mode="guide", recipient="Claude", platform="macos",
        background_available=True)
    assert mac["surface"] == "menu_bar"
    assert mac["icon"]["state"] == "working"
    assert mac["stop"]["enabled"] is True
    assert mac["stop"]["shortcut"] == "Esc twice"
    assert mac["recent_tasks"][0]["title"] == "Old task"
    assert mac["sending_indicator"] == "Sending to Claude"
    assert [m["selected"] for m in mac["modes"]] == \
        [True, False, False]

    linux_no_tray = overlay.compact_surface(
        {}, platform="linux", tray_available=False,
        mic_available=False)
    assert linux_no_tray["surface"] == "compact_window"
    assert "no tray" in linux_no_tray["fallback_reason"]
    assert linux_no_tray["talk"]["enabled"] is False
    background = [m for m in linux_no_tray["modes"]
                  if m["mode"] == "background"][0]
    assert background["enabled"] is False and background["reason"]

    win = overlay.compact_surface({}, platform="windows")
    assert win["surface"] == "tray"
    waiting = overlay.compact_surface(
        {"pending_confirmation": {"summary": "x"}},
        platform="windows")
    assert waiting["icon"]["state"] == "waiting"
