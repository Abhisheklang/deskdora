"""Local vision fallback: OCR text grounding for screens the
accessibility tree cannot describe (canvas apps, remote desktops,
games, image-only buttons).

The accessibility tree stays the primary source. This module only
adds what it can read off a screenshot with a local OCR engine
(tesseract, when installed on the machine). Nothing leaves the
machine: there is no cloud OCR path and no screenshot upload.

Grounding output is a list of numbered marks. Marks from the
accessibility tree come first because they carry real roles and
names; OCR marks fill the gaps the tree left. A click proposed
from a mark is an ordinary ``click_at`` plan step, which the safety
layer always sends to human confirmation (a coordinate carries no
name, so it can never prove itself safe). This module never clicks
on its own: ``execute_proposed_click`` goes through the same
ConfirmationGate as every other step.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from dataclasses import asdict, dataclass, field

from . import safety


class VisionUnavailable(RuntimeError):
    """OCR or image handling cannot run on this machine right now.
    Raised instead of returning empty or invented results."""


@dataclass
class OcrWord:
    text: str
    x: int
    y: int
    w: int
    h: int
    confidence: float = 0.0
    block: int = 0
    paragraph: int = 0
    line: int = 0

    @property
    def center(self):
        return (self.x + self.w // 2, self.y + self.h // 2)

    def to_dict(self):
        return asdict(self)


@dataclass
class TextLine:
    text: str
    x: int
    y: int
    w: int
    h: int
    confidence: float = 0.0
    words: list = field(default_factory=list)

    @property
    def center(self):
        return (self.x + self.w // 2, self.y + self.h // 2)

    def to_dict(self):
        d = asdict(self)
        d.pop("words", None)
        return d


@dataclass
class Mark:
    number: int            # 1-based label a planner can refer to
    source: str            # "atspi" or "ocr"
    label: str
    role: str = ""
    x: int = 0
    y: int = 0
    w: int = 0
    h: int = 0
    element_idx: int | None = None   # perception Element.idx, atspi only
    confidence: float | None = None  # OCR confidence, ocr only

    @property
    def center(self):
        return (self.x + self.w // 2, self.y + self.h // 2)

    def to_dict(self):
        d = asdict(self)
        d["center"] = list(self.center)
        return d


# ---------------------------------------------------------------- OCR

_LANG_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_+-]*$")


def tesseract_path(explicit=None):
    if explicit:
        return explicit if os.path.isfile(explicit) else None
    return shutil.which("tesseract")


def ocr_status(explicit=None):
    path = tesseract_path(explicit)
    if path:
        return {"available": True, "engine": "tesseract", "path": path,
                "detail": "Local OCR through tesseract on this machine."}
    return {"available": False, "engine": None, "path": None,
            "detail": "tesseract is not installed, so screenshot text "
                      "cannot be read. Install tesseract-ocr to enable "
                      "OCR grounding."}


def parse_tesseract_tsv(tsv, min_confidence=0.0):
    """Parse tesseract TSV output into words with boxes.

    Rows with no text or a negative confidence are structural rows
    (page, block, line) and are skipped."""
    lines = [ln for ln in (tsv or "").splitlines() if ln.strip()]
    if not lines:
        return []
    header = lines[0].split("\t")
    try:
        col = {name: header.index(name) for name in
               ("block_num", "par_num", "line_num", "left", "top",
                "width", "height", "conf", "text")}
    except ValueError:
        raise VisionUnavailable("tesseract output was not in TSV form")
    words = []
    for row in lines[1:]:
        parts = row.split("\t")
        if len(parts) < len(header):
            parts += [""] * (len(header) - len(parts))
        text = parts[col["text"]].strip()
        if not text:
            continue
        try:
            conf = float(parts[col["conf"]])
            x = int(float(parts[col["left"]]))
            y = int(float(parts[col["top"]]))
            w = int(float(parts[col["width"]]))
            h = int(float(parts[col["height"]]))
            block = int(parts[col["block_num"]] or 0)
            par = int(parts[col["par_num"]] or 0)
            line = int(parts[col["line_num"]] or 0)
        except ValueError:
            continue
        if conf < 0 or conf < min_confidence or w <= 0 or h <= 0:
            continue
        words.append(OcrWord(text=text, x=x, y=y, w=w, h=h,
                             confidence=conf, block=block,
                             paragraph=par, line=line))
    return words


def run_ocr(image_path, lang="eng", psm=6, timeout=60,
            tesseract_bin=None, runner=None):
    """OCR one local image file. Returns a list of OcrWord.

    Raises VisionUnavailable when tesseract is missing, the image
    is missing, or the engine fails. Never returns a guess."""
    if not _LANG_RE.match(lang or ""):
        raise ValueError(f"invalid OCR language {lang!r}")
    if not isinstance(psm, int) or isinstance(psm, bool) \
            or not (0 <= psm <= 13):
        raise ValueError("psm must be an integer in 0..13")
    binary = tesseract_path(tesseract_bin)
    if not binary:
        raise VisionUnavailable(ocr_status(tesseract_bin)["detail"])
    if not os.path.isfile(image_path):
        raise VisionUnavailable(f"screenshot file not found: {image_path}")
    run = runner or subprocess.run
    try:
        res = run([binary, os.path.abspath(image_path), "stdout",
                   "--psm", str(psm), "-l", lang, "tsv"],
                  capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise VisionUnavailable(f"tesseract could not run: {exc}") from exc
    if res.returncode != 0:
        detail = (res.stderr or "").strip().splitlines()
        raise VisionUnavailable(
            "tesseract failed: " + (detail[-1] if detail else
                                    f"exit code {res.returncode}"))
    return parse_tesseract_tsv(res.stdout)


def group_lines(words):
    """Group OCR words into reading lines using the block, paragraph
    and line numbers tesseract reports. Words without line numbers
    fall back to vertical overlap grouping."""
    groups = {}
    order = []
    for word in words:
        key = (word.block, word.paragraph, word.line)
        if key == (0, 0, 0):
            key = ("y", word.y // max(1, word.h))
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(word)
    lines = []
    for key in order:
        ws = sorted(groups[key], key=lambda w: w.x)
        x = min(w.x for w in ws)
        y = min(w.y for w in ws)
        right = max(w.x + w.w for w in ws)
        bottom = max(w.y + w.h for w in ws)
        conf = sum(w.confidence for w in ws) / len(ws)
        lines.append(TextLine(
            text=" ".join(w.text for w in ws), x=x, y=y,
            w=right - x, h=bottom - y, confidence=round(conf, 1),
            words=ws))
    lines.sort(key=lambda ln: (ln.y, ln.x))
    return lines


def screenshot_text_map(words):
    """A plain reading-order map of the text in a screenshot."""
    lines = group_lines(words)
    return {
        "lines": [dict(ln.to_dict(), center=list(ln.center))
                  for ln in lines],
        "plain_text": "\n".join(ln.text for ln in lines),
        "word_count": len(words),
    }


# ---------------------------------------------------------------- marks

def _overlap_ratio(a, b):
    """Intersection over the smaller box. 1.0 means one box sits
    inside the other, which is how an OCR word inside a known
    button shows up."""
    ix = max(0, min(a.x + a.w, b.x + b.w) - max(a.x, b.x))
    iy = max(0, min(a.y + a.h, b.y + b.h) - max(a.y, b.y))
    inter = ix * iy
    smaller = min(a.w * a.h, b.w * b.h)
    return inter / smaller if smaller else 0.0


def build_marks(elements=(), ocr_words=(), min_confidence=40.0,
                granularity="line"):
    """Merge accessibility elements and OCR text into numbered marks.

    Accessibility marks come first. An OCR line (or word, with
    granularity="word") becomes a mark only when it does not sit
    mostly inside a mark that already exists, so a button the tree
    already names is not listed twice under two numbers."""
    if granularity not in ("line", "word"):
        raise ValueError("granularity must be 'line' or 'word'")
    marks = []
    for el in elements or ():
        if el.w <= 0 or el.h <= 0:
            continue
        label = el.name or el.label or el.role
        marks.append(Mark(number=len(marks) + 1, source="atspi",
                          label=label, role=el.role, x=el.x, y=el.y,
                          w=el.w, h=el.h, element_idx=el.idx))
    kept = [w for w in (ocr_words or ()) if w.confidence >= min_confidence]
    units = group_lines(kept) if granularity == "line" else kept
    for unit in units:
        if any(_overlap_ratio(unit, m) >= 0.6 for m in marks):
            continue
        marks.append(Mark(number=len(marks) + 1, source="ocr",
                          label=unit.text, role="text", x=unit.x,
                          y=unit.y, w=unit.w, h=unit.h,
                          confidence=unit.confidence))
    return marks


def marks_from_observation(observation, ocr_words=(), **kwargs):
    return build_marks(getattr(observation, "elements", ()),
                       ocr_words, **kwargs)


def marks_summary(marks, limit=160):
    """Compact numbered list for a planner prompt."""
    out = []
    for mark in marks[:limit]:
        cx, cy = mark.center
        bits = f"[{mark.number}] {mark.role or 'element'} '{mark.label}'"
        bits += f" ({mark.source}, centre {cx},{cy})"
        out.append(bits)
    return "\n".join(out)


def find_marks(marks, query):
    """Marks whose label matches the query, exact matches first."""
    q = (query or "").strip().lower()
    if not q:
        return []
    exact = [m for m in marks if m.label.strip().lower() == q]
    partial = [m for m in marks
               if m not in exact and q in m.label.lower()]
    return exact + partial


def propose_click(mark):
    """Turn a mark into a click_at plan step.

    The step carries where the mark came from so the confirmation
    card and audit log can show it. classify_step treats every
    click_at as destructive, so this proposal cannot run without
    human confirmation, whatever the label says."""
    cx, cy = mark.center
    step = {
        "action": "click_at",
        "x": int(cx),
        "y": int(cy),
        "vision": {
            "source": mark.source,
            "label": mark.label,
            "mark": mark.number,
            "confidence": mark.confidence,
        },
    }
    assert safety.classify_step(step) == "destructive"
    return step


def propose_click_for_text(marks, query):
    """Propose a click for the one mark matching query.

    Raises LookupError when nothing matches or the match is
    ambiguous, rather than picking a spot and hoping."""
    found = find_marks(marks, query)
    if not found:
        raise LookupError(f"no on-screen text matches {query!r}")
    exact = [m for m in found
             if m.label.strip().lower() == query.strip().lower()]
    chosen = exact if exact else found
    if len(chosen) > 1:
        labels = ", ".join(f"[{m.number}] {m.label!r}" for m in chosen)
        raise LookupError(
            f"{query!r} matches more than one mark: {labels}")
    return propose_click(chosen[0])


def execute_proposed_click(step, gate, click_fn, description=""):
    """Run a proposed coordinate click through the confirmation gate.

    Returns True only when the gate approved and the click ran.
    A denied or unapproved step clicks nothing."""
    if not isinstance(step, dict) or step.get("action") != "click_at":
        raise ValueError("execute_proposed_click needs a click_at step")
    label = (step.get("vision") or {}).get("label", "")
    desc = description or (
        f"Click '{label}' at {step['x']},{step['y']}" if label
        else f"Click at {step['x']},{step['y']}")
    if not gate.check(step, desc):
        return False
    click_fn(int(step["x"]), int(step["y"]))
    return True


# ---------------------------------------------------------------- zoom

@dataclass
class ZoomCrop:
    """A rectangular region of a screenshot, for reading small text
    at higher effective resolution. Coordinates are in the original
    image; scale is how much the crop will be enlarged."""
    x: int
    y: int
    w: int
    h: int
    image_w: int
    image_h: int
    scale: float = 2.0

    def to_dict(self):
        return asdict(self)

    def screen_point(self, crop_x, crop_y):
        """Map a point in enlarged crop pixels back to the screen."""
        return (int(round(self.x + crop_x / self.scale)),
                int(round(self.y + crop_y / self.scale)))

    def crop_point(self, screen_x, screen_y):
        return (int(round((screen_x - self.x) * self.scale)),
                int(round((screen_y - self.y) * self.scale)))


def zoom_crop_around(center_x, center_y, image_w, image_h,
                     crop_w=480, crop_h=320, scale=2.0):
    """A crop box centred on a point, clamped inside the image."""
    if image_w <= 0 or image_h <= 0:
        raise ValueError("image size must be positive")
    w = max(1, min(int(crop_w), image_w))
    h = max(1, min(int(crop_h), image_h))
    x = int(round(center_x - w / 2))
    y = int(round(center_y - h / 2))
    x = max(0, min(x, image_w - w))
    y = max(0, min(y, image_h - h))
    return ZoomCrop(x=x, y=y, w=w, h=h, image_w=image_w,
                    image_h=image_h, scale=float(scale))


def zoom_crop_for_mark(mark, image_w, image_h, pad=120, scale=2.0):
    cx, cy = mark.center
    return zoom_crop_around(cx, cy, image_w, image_h,
                            crop_w=mark.w + 2 * pad,
                            crop_h=mark.h + 2 * pad, scale=scale)


def crop_image(source_path, dest_path, crop, runner=None):
    """Write the crop region of an image to dest_path, enlarged by
    crop.scale. Uses Pillow when present, else ffmpeg. Raises
    VisionUnavailable when neither is available."""
    if not os.path.isfile(source_path):
        raise VisionUnavailable(f"image file not found: {source_path}")
    try:
        from PIL import Image
    except ImportError:
        Image = None
    if Image is not None:
        with Image.open(source_path) as img:
            region = img.crop((crop.x, crop.y,
                               crop.x + crop.w, crop.y + crop.h))
            if crop.scale != 1.0:
                region = region.resize(
                    (max(1, int(crop.w * crop.scale)),
                     max(1, int(crop.h * crop.scale))))
            region.save(dest_path)
        return dest_path
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise VisionUnavailable(
            "cropping a screenshot needs Pillow or ffmpeg, and "
            "neither is installed")
    out_w = max(1, int(crop.w * crop.scale))
    out_h = max(1, int(crop.h * crop.scale))
    vf = (f"crop={crop.w}:{crop.h}:{crop.x}:{crop.y},"
          f"scale={out_w}:{out_h}")
    run = runner or subprocess.run
    res = run([ffmpeg, "-y", "-v", "error", "-i", str(source_path),
               "-vf", vf, str(dest_path)],
              capture_output=True, text=True, timeout=60)
    if res.returncode != 0 or not os.path.isfile(dest_path):
        detail = (res.stderr or "").strip().splitlines()
        raise VisionUnavailable(
            "ffmpeg crop failed: " + (detail[-1] if detail else
                                      f"exit code {res.returncode}"))
    return dest_path


def ocr_zoomed(image_path, crop, dest_path, **ocr_kwargs):
    """Crop, enlarge and OCR one region. Word boxes come back in
    original screenshot coordinates, ready for build_marks."""
    crop_image(image_path, dest_path, crop)
    words = run_ocr(dest_path, **ocr_kwargs)
    for word in words:
        word.x, word.y = crop.screen_point(word.x, word.y)
        word.w = max(1, int(round(word.w / crop.scale)))
        word.h = max(1, int(round(word.h / crop.scale)))
    return words
