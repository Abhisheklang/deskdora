"""Change-gated screen stream.

A capture source is polled at a few frames per second. Most polls
show the same screen, so a frame is only kept when it changed
enough, or when the heartbeat is due and a fresh frame is owed even
though nothing moved. Kept frames live in a small ring with sequence
numbers; consumers ask for the newest frame, wait for the first one,
wait for a change after a sequence they already saw, and refuse
frames that have gone stale.

Private one-app capture binds the stream to one app instance (app
id, process id and process start time). If a capture comes back from
anything else, or with no identity at all, the stream fails closed:
it raises and keeps nothing. There is no fallback to the full
screen, ever. That fallback is exactly what private capture exists
to prevent.

The source is any callable returning a RawCapture, which keeps this
testable with fakes and lets each platform driver supply its own
grab. Downscaling is a dimension rule here; a source that returns
encoded bytes larger than the cap gets resized when Pillow is
present, and is otherwise kept as-is with the fact recorded in
stats rather than silently dropped.
"""
from __future__ import annotations

import hashlib
import io
import threading
import time
from dataclasses import dataclass

from .protocol import ElementTable, ProtocolError  # noqa: F401  (re-export)


class StreamError(Exception):
    pass


class PrivateCaptureError(StreamError):
    """Private capture could not prove the frame is the bound app."""

    code = "no_target_app"


class StaleFrameError(StreamError):
    code = "stale_frame"


@dataclass
class RawCapture:
    data: bytes
    width: int
    height: int
    mime: str = "image/png"
    thumbnail: bytes = b""     # small grayscale bytes for the gate
    app_id: str = ""
    pid: int = 0
    process_start: float = 0.0
    window_id: str = ""


@dataclass(frozen=True)
class PrivateTarget:
    """One app instance. All three fields must match a capture."""
    app_id: str
    pid: int
    process_start: float

    def matches(self, raw):
        return bool(raw.app_id) and raw.app_id == self.app_id \
            and int(raw.pid or 0) == int(self.pid) \
            and float(raw.process_start or 0) == float(
                self.process_start)


@dataclass
class Frame:
    seq: int
    data: bytes
    width: int
    height: int
    mime: str
    captured_at: float
    verified_at: float
    changed: bool
    heartbeat: bool = False
    app_id: str = ""
    digest: str = ""
    changed_rect: dict = None

    def age(self, now=None):
        return (now if now is not None else time.monotonic()) \
            - self.verified_at

    def metadata(self):
        out = {"seq": self.seq, "width": self.width,
               "height": self.height, "changed": self.changed,
               "heartbeat": self.heartbeat, "app": self.app_id,
               "captured_at": self.captured_at}
        if self.changed_rect:
            out["changed_rect"] = self.changed_rect
        return out


def downscale_dimensions(width, height, long_edge):
    """Aspect kept, long edge capped. Never upscales."""
    width, height = int(width), int(height)
    if width <= 0 or height <= 0 or not long_edge:
        return width, height
    longest = max(width, height)
    if longest <= long_edge:
        return width, height
    scale = long_edge / longest
    return max(1, round(width * scale)), max(1, round(height * scale))


def _diff_ratio(old, new):
    """Fraction of sampled bytes that differ, 0..1."""
    if not old or not new:
        return 1.0
    if len(old) != len(new):
        return 1.0
    step = max(1, len(old) // 4096)
    sampled = changed = 0
    for i in range(0, len(old), step):
        sampled += 1
        if abs(old[i] - new[i]) > 8:
            changed += 1
    return changed / sampled if sampled else 0.0


class ScreenStream:
    def __init__(self, source, fps=4.0, heartbeat_s=2.0,
                 ring_size=8, change_threshold=0.002,
                 long_edge=1600, private_target=None,
                 exclude_apps=(), clock=None):
        if not callable(source):
            raise StreamError("capture source must be callable")
        self.source = source
        self.fps = float(fps)
        self.heartbeat_s = float(heartbeat_s)
        self.ring_size = max(1, int(ring_size))
        self.change_threshold = float(change_threshold)
        self.long_edge = int(long_edge) if long_edge else 0
        self.private_target = private_target
        self.exclude_apps = {str(a).lower() for a in exclude_apps}
        self._clock = clock or time.monotonic
        self._ring = []
        self._seq = 0
        self._last_gate_bytes = b""
        self._last_kept_at = None
        self._cond = threading.Condition()
        self._thread = None
        self._stop = threading.Event()
        self.stats = {"grabs": 0, "kept": 0, "unchanged": 0,
                      "heartbeats": 0, "errors": 0,
                      "changed_count": 0, "grab_ms": 0.0,
                      "oversized_kept": 0}
        self.last_error = ""

    # -- one poll ----------------------------------------------------

    def poll_once(self):
        """Grab once. Returns the kept Frame, or None when the
        screen did not change and no heartbeat is due. The newest
        kept frame's verified time still moves, so an unchanged
        screen is provably current rather than merely old."""
        started = self._clock()
        try:
            raw = self.source()
        except PrivateCaptureError:
            raise
        except Exception as exc:
            self.stats["errors"] += 1
            self.last_error = str(exc)
            raise StreamError(f"capture failed: {exc}") from exc
        self.stats["grabs"] += 1
        self.stats["grab_ms"] += (self._clock() - started) * 1000
        if raw is None or not raw.data:
            self.stats["errors"] += 1
            self.last_error = "capture returned no frame"
            if self.private_target:
                raise PrivateCaptureError(
                    "private capture returned no frame; refusing "
                    "to fall back to the full screen")
            raise StreamError("capture returned no frame")
        self._check_identity(raw)
        now = self._clock()
        gate = raw.thumbnail or raw.data
        ratio = _diff_ratio(self._last_gate_bytes, gate) \
            if self._ring else 1.0
        changed = ratio > self.change_threshold
        heartbeat_due = self._last_kept_at is None or \
            now - self._last_kept_at >= self.heartbeat_s
        if not changed and not heartbeat_due:
            self.stats["unchanged"] += 1
            with self._cond:
                if self._ring:
                    self._ring[-1].verified_at = now
            return None
        data, width, height = self._maybe_downscale(raw)
        self._seq += 1
        frame = Frame(
            seq=self._seq, data=data, width=width, height=height,
            mime=raw.mime, captured_at=now, verified_at=now,
            changed=changed, heartbeat=bool(heartbeat_due
                                            and not changed),
            app_id=raw.app_id,
            digest=hashlib.sha256(data).hexdigest()[:16])
        self._last_gate_bytes = gate
        self._last_kept_at = now
        self.stats["kept"] += 1
        if changed:
            self.stats["changed_count"] += 1
        if frame.heartbeat:
            self.stats["heartbeats"] += 1
        with self._cond:
            self._ring.append(frame)
            del self._ring[:-self.ring_size]
            self._cond.notify_all()
        return frame

    def _check_identity(self, raw):
        from .safety import is_denied_app
        if raw.app_id and is_denied_app(raw.app_id):
            self.stats["errors"] += 1
            self.last_error = "denied app captured; frame dropped"
            raise PrivateCaptureError(
                "capture came from a password manager or secure "
                "prompt; frame dropped")
        if raw.app_id and raw.app_id.lower() in self.exclude_apps:
            self.stats["errors"] += 1
            self.last_error = f"excluded app captured: {raw.app_id}"
            raise PrivateCaptureError(
                f"capture came from excluded app {raw.app_id!r}; "
                "frame dropped")
        if self.private_target and not self.private_target.matches(raw):
            self.stats["errors"] += 1
            self.last_error = (
                f"private capture identity mismatch: wanted "
                f"{self.private_target.app_id} pid "
                f"{self.private_target.pid}, got "
                f"{raw.app_id or 'unknown'} pid {raw.pid or 0}")
            raise PrivateCaptureError(
                self.last_error + ". Failing closed: no frame kept "
                "and no full-screen fallback.")

    def _maybe_downscale(self, raw):
        width, height = downscale_dimensions(
            raw.width, raw.height, self.long_edge)
        if (width, height) == (raw.width, raw.height):
            return raw.data, width, height
        try:
            from PIL import Image
        except ImportError:
            self.stats["oversized_kept"] += 1
            return raw.data, raw.width, raw.height
        try:
            image = Image.open(io.BytesIO(raw.data))
            image = image.resize((width, height))
            buf = io.BytesIO()
            fmt = "JPEG" if "jpeg" in raw.mime or "jpg" in raw.mime \
                else "PNG"
            image.convert("RGB").save(buf, format=fmt)
            return buf.getvalue(), width, height
        except Exception:
            self.stats["oversized_kept"] += 1
            return raw.data, raw.width, raw.height

    # -- consumers ---------------------------------------------------

    def latest(self, max_age_s=None):
        with self._cond:
            frame = self._ring[-1] if self._ring else None
        if frame is None:
            raise StaleFrameError("no frame captured yet")
        if max_age_s is not None and frame.age(self._clock()) \
                > max_age_s:
            raise StaleFrameError(
                f"newest frame is {frame.age(self._clock()):.1f}s "
                f"old, over the {max_age_s}s limit; capture again "
                "before acting")
        return frame

    def frame(self, seq):
        with self._cond:
            for frame in self._ring:
                if frame.seq == seq:
                    return frame
        raise StaleFrameError(
            f"frame {seq} has left the ring; observe again")

    def check_fresh(self, frame, max_age_s):
        if frame.age(self._clock()) > max_age_s:
            raise StaleFrameError(
                f"frame {frame.seq} is stale "
                f"({frame.age(self._clock()):.1f}s old)")
        return frame

    def wait_for_first(self, timeout=5.0):
        return self._wait_for(lambda: self._ring[-1]
                              if self._ring else None, timeout,
                              "first frame")

    def wait_for_change(self, after_seq, timeout=5.0):
        def probe():
            for frame in reversed(self._ring):
                if frame.seq > after_seq and frame.changed:
                    return frame
            return None
        return self._wait_for(probe, timeout,
                              f"change after frame {after_seq}")

    def _wait_for(self, probe, timeout, what):
        deadline = time.monotonic() + timeout
        with self._cond:
            while True:
                found = probe()
                if found is not None:
                    return found
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise StaleFrameError(
                        f"timed out waiting for {what}")
                self._cond.wait(min(remaining, 0.25))

    def element_table(self, elements, limit=200):
        """Numbered elements tied to the newest frame sequence."""
        frame = self.latest()
        return ElementTable(elements, frame_seq=frame.seq,
                            limit=limit)

    # -- background thread -------------------------------------------

    def start(self):
        if self._thread and self._thread.is_alive():
            return self
        self._stop.clear()
        interval = 1.0 / self.fps if self.fps > 0 else 0.25

        def loop():
            while not self._stop.is_set():
                try:
                    self.poll_once()
                except PrivateCaptureError:
                    # Fail closed and stop: retrying a private
                    # stream that lost its app could only ever
                    # produce frames we must not keep.
                    self._stop.set()
                    break
                except StreamError:
                    pass  # last_error carries it; the loop survives
                self._stop.wait(interval)

        self._thread = threading.Thread(target=loop, daemon=True,
                                        name="deskdora-stream")
        self._thread.start()
        return self

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)
            self._thread = None

    def __enter__(self):
        return self.start()

    def __exit__(self, *exc):
        self.stop()
        return False
