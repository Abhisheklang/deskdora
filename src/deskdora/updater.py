"""Self-update check: look, verify, and hand over. Never install.

DeskDora can ask GitHub whether a newer release exists, download
the package the user picks, and check its SHA-256 against the
checksum published with that release. Installing stays the user's
act, through their package manager, with the command shown to
them. There is no silent update, no background download, and no
code path here that runs an installer: a desktop agent that can
click things should not also be able to replace itself quietly.

Network happens only when check_for_update or download is called.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import urllib.error
import urllib.request

from . import __version__

REPO = "Abhisheklang/deskdora"
API_URL = f"https://api.github.com/repos/{REPO}/releases/latest"
MAX_DOWNLOAD_BYTES = 512 * 1024 * 1024
_VERSION_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)(?:[-+].*)?$")


class UpdateError(Exception):
    pass


def parse_version(text):
    match = _VERSION_RE.match(str(text or "").strip())
    if not match:
        return None
    return tuple(int(part) for part in match.groups())


def _fetch_json(url, timeout, opener):
    req = urllib.request.Request(url, headers={
        "Accept": "application/vnd.github+json",
        "User-Agent": f"deskdora/{__version__}"})
    try:
        with opener(req, timeout=timeout) as resp:
            return json.loads(resp.read(1024 * 1024).decode(
                "utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        raise UpdateError(f"GitHub answered HTTP {exc.code}")
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise UpdateError(f"cannot reach GitHub: {exc}")
    except json.JSONDecodeError:
        raise UpdateError("GitHub sent a non-JSON reply")


def check_for_update(current=None, timeout=10.0, opener=None,
                     api_url=API_URL):
    """Ask GitHub for the latest release and compare versions."""
    current = current or __version__
    current_tuple = parse_version(current)
    if current_tuple is None:
        raise UpdateError(f"cannot parse current version {current!r}")
    release = _fetch_json(api_url, timeout,
                          opener or urllib.request.urlopen)
    tag = str(release.get("tag_name") or "")
    latest_tuple = parse_version(tag)
    if latest_tuple is None:
        raise UpdateError(f"latest release tag {tag!r} is not a version")
    assets = []
    for asset in release.get("assets") or []:
        if isinstance(asset, dict) and asset.get("name"):
            assets.append({
                "name": str(asset["name"]),
                "url": str(asset.get("browser_download_url") or ""),
                "size": int(asset.get("size") or 0)})
    return {"current": current, "latest": tag.lstrip("v"),
            "update_available": latest_tuple > current_tuple,
            "release_url": str(release.get("html_url") or ""),
            "notes": str(release.get("body") or "")[:4000],
            "assets": assets,
            "checksum_asset": _find_checksum_asset(assets)}


def _find_checksum_asset(assets):
    for asset in assets:
        name = asset["name"].lower()
        if name in ("sha256sums", "sha256sums.txt", "checksums.txt",
                    "checksums.sha256"):
            return asset
    return None


def parse_checksums(text):
    """Parse sha256sum-format lines into {filename: hex digest}."""
    out = {}
    for line in str(text or "").splitlines():
        parts = line.strip().split()
        if len(parts) >= 2 and re.fullmatch(r"[0-9a-fA-F]{64}",
                                            parts[0]):
            name = parts[1].lstrip("*")
            out[os.path.basename(name)] = parts[0].lower()
    return out


def sha256_of(path):
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def download_and_verify(asset, checksum_text, dest_dir, timeout=60.0,
                        opener=None):
    """Download one release asset and verify it before saying so.

    checksum_text is the contents of the release's checksum file.
    A missing entry or a mismatch deletes the download and raises:
    an unverified package is not left lying around looking usable.
    Returns the verified path plus the install command for the
    user to run themselves.
    """
    name = os.path.basename(str(asset.get("name") or ""))
    url = str(asset.get("url") or "")
    if not name or not url.startswith("https://"):
        raise UpdateError("asset needs a name and an https download url")
    expected = parse_checksums(checksum_text).get(name)
    if not expected:
        raise UpdateError(
            f"the release checksum file has no entry for {name}; "
            "refusing to download something that cannot be verified")
    os.makedirs(dest_dir, exist_ok=True)
    dest = os.path.join(dest_dir, name)
    req = urllib.request.Request(url, headers={
        "User-Agent": f"deskdora/{__version__}"})
    opener = opener or urllib.request.urlopen
    written = 0
    try:
        with opener(req, timeout=timeout) as resp, \
                open(dest, "wb") as fh:
            while True:
                chunk = resp.read(1024 * 1024)
                if not chunk:
                    break
                written += len(chunk)
                if written > MAX_DOWNLOAD_BYTES:
                    raise UpdateError("download larger than expected; "
                                      "stopping")
                fh.write(chunk)
    except UpdateError:
        _remove(dest)
        raise
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        _remove(dest)
        raise UpdateError(f"download failed: {exc}")
    actual = sha256_of(dest)
    if actual != expected:
        _remove(dest)
        raise UpdateError(
            f"checksum mismatch for {name}: expected {expected}, "
            f"got {actual}. The download was deleted.")
    return {"path": dest, "sha256": actual, "verified": True,
            "install_hint": _install_hint(dest)}


def _install_hint(path):
    if path.endswith(".deb"):
        return (f"Install it yourself with: sudo apt install {path}")
    return f"Verified download saved at {path}; install it your way."


def _remove(path):
    try:
        os.unlink(path)
    except OSError:
        pass
