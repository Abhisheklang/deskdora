"""Self-update: look, verify, stage, and install only when asked.

DeskDora can ask GitHub whether a newer release exists, download
the package the user picks, and check its SHA-256 against the
checksum published with that release. A verified package can be
staged, then installed into a DeskDora-owned install directory
with the previous version kept for rollback - but only from an
explicit user action (``confirm=True``). There is no silent
update, no background download, and no installer is ever run
behind the user's back: a desktop agent that can click things
should not also be able to replace itself quietly. System
packages (.deb, .dmg) still install through the operating
system, with the command shown to the user.

Network happens only when a check or download function is called.
The daily check is opt-in and only ever asks; it never downloads.
"""

from __future__ import annotations
import logging

import hashlib
import json
import os
import re
import shutil
import sys
import tarfile
import time
import urllib.error
import urllib.request
import zipfile
from datetime import datetime, timezone
from xml.sax.saxutils import escape as _xml_escape

from . import __version__

log = logging.getLogger(__name__)

REPO = "Abhisheklang/deskdora"
API_URL = f"https://api.github.com/repos/{REPO}/releases/latest"
MAX_DOWNLOAD_BYTES = 512 * 1024 * 1024
MAX_EXTRACT_BYTES = 1024 * 1024 * 1024
MAX_EXTRACT_MEMBERS = 10000
TRUST_NOTE = (
    "Checksum verification only: the checksum and package come from the same "
    "release, so this detects corruption, not a compromised release. Verify "
    "the GitHub provenance attestation with gh attestation verify before installing."
)
_VERSION_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)(?:[-+].*)?$")


class UpdateError(Exception):
    pass


def parse_version(text):
    match = _VERSION_RE.match(str(text or "").strip())
    if not match:
        return None
    return tuple(int(part) for part in match.groups())


def _fetch_json(url, timeout, opener):
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": f"deskdora/{__version__}",
        },
    )
    try:
        with opener(req, timeout=timeout) as resp:
            raw = resp.read(1024 * 1024 + 1)
            if len(raw) > 1024 * 1024:
                raise UpdateError("GitHub reply too large")
            data = json.loads(raw.decode("utf-8", "replace"))
            if not isinstance(data, dict):
                raise UpdateError("GitHub sent an unexpected reply shape")
            return data
    except urllib.error.HTTPError as exc:
        raise UpdateError(f"GitHub answered HTTP {exc.code}")
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise UpdateError(f"cannot reach GitHub: {exc}")
    except json.JSONDecodeError:
        raise UpdateError("GitHub sent a non-JSON reply")


def check_for_update(current=None, timeout=10.0, opener=None, api_url=API_URL):
    """Ask GitHub for the latest release and compare versions."""
    current = current or __version__
    current_tuple = parse_version(current)
    if current_tuple is None:
        raise UpdateError(f"cannot parse current version {current!r}")
    release = _fetch_json(api_url, timeout, opener or urllib.request.urlopen)
    tag = str(release.get("tag_name") or "")
    latest_tuple = parse_version(tag)
    if latest_tuple is None:
        raise UpdateError(f"latest release tag {tag!r} is not a version")
    assets = []
    raw_assets = release.get("assets") or []
    if not isinstance(raw_assets, list):
        raise UpdateError("GitHub sent an unexpected assets shape")
    for asset in raw_assets:
        if isinstance(asset, dict) and asset.get("name"):
            try:
                size = int(asset.get("size") or 0)
            except (TypeError, ValueError):
                raise UpdateError("GitHub sent a non-numeric asset size")
            if size < 0:
                raise UpdateError("GitHub sent a negative asset size")
            assets.append(
                {
                    "name": str(asset["name"]),
                    "url": str(asset.get("browser_download_url") or ""),
                    "size": size,
                }
            )
    return {
        "current": current,
        "latest": tag.lstrip("v"),
        "update_available": latest_tuple > current_tuple,
        "release_url": str(release.get("html_url") or ""),
        "notes": str(release.get("body") or "")[:4000],
        "assets": assets,
        "checksum_asset": _find_checksum_asset(assets),
        "trust_note": TRUST_NOTE,
    }


def _find_checksum_asset(assets):
    for asset in assets:
        name = asset["name"].lower()
        if name in (
            "sha256sums",
            "sha256sums.txt",
            "checksums.txt",
            "checksums.sha256",
        ):
            return asset
    return None


def parse_checksums(text):
    """Parse sha256sum-format lines into {filename: hex digest}."""
    out = {}
    for line in str(text or "").splitlines():
        parts = line.strip().split()
        if len(parts) >= 2 and re.fullmatch(r"[0-9a-fA-F]{64}", parts[0]):
            name = parts[1].lstrip("*")
            out[os.path.basename(name)] = parts[0].lower()
    return out


def sha256_of(path):
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def download_and_verify(asset, checksum_text, dest_dir, timeout=60.0, opener=None):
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
            "refusing to download something that cannot be verified"
        )
    os.makedirs(dest_dir, exist_ok=True)
    dest = os.path.join(dest_dir, name)
    req = urllib.request.Request(url, headers={"User-Agent": f"deskdora/{__version__}"})
    opener = opener or urllib.request.urlopen
    written = 0
    try:
        with opener(req, timeout=timeout) as resp, open(dest, "wb") as fh:
            while True:
                chunk = resp.read(1024 * 1024)
                if not chunk:
                    break
                written += len(chunk)
                if written > MAX_DOWNLOAD_BYTES:
                    raise UpdateError("download larger than expected; stopping")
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
            f"got {actual}. The download was deleted."
        )
    return {
        "path": dest,
        "sha256": actual,
        "verified": True,
        "install_hint": _install_hint(dest),
    }


def _install_hint(path):
    if path.endswith(".deb"):
        return f"Install it yourself with: sudo apt install {path}"
    return f"Verified download saved at {path}; install it your way."


def _remove(path):
    try:
        os.unlink(path)
    except OSError as _exc:
        log.warning("suppressed error in updater: %s", _exc)


# ----------------------------------------------------------------------
# Daily check (opt-in). Asking is all it does: no download, no install.
# ----------------------------------------------------------------------

# Stored under config["updates"]. Off until the user turns it on in
# onboarding or Settings; the check itself is one request to
# api.github.com and is covered by the disclosure screen.
UPDATE_DEFAULTS = {
    "daily_check": False,
    "last_checked_at": 0,
    "last_seen_version": "",
}

CHECK_INTERVAL_SECONDS = 24 * 60 * 60


def due_for_update_check(state, now=None):
    """True when the opt-in daily check may run now."""
    state = {**UPDATE_DEFAULTS, **(state or {})}
    if not state["daily_check"]:
        return False
    now = time.time() if now is None else float(now)
    try:
        last = float(state["last_checked_at"] or 0)
    except (TypeError, ValueError):
        last = 0
    return now - last >= CHECK_INTERVAL_SECONDS


def mark_checked(state, info=None, now=None):
    """Return updated check state after a check ran."""
    updated = {**UPDATE_DEFAULTS, **(state or {})}
    updated["last_checked_at"] = time.time() if now is None else float(now)
    if info and info.get("latest"):
        updated["last_seen_version"] = str(info["latest"])
    return updated


# ----------------------------------------------------------------------
# Checksums file: write and verify a whole release directory.
# ----------------------------------------------------------------------


def checksums_text(paths):
    """sha256sum-format lines for the given files, sorted by name."""
    lines = []
    for path in sorted(paths, key=lambda p: os.path.basename(p)):
        lines.append(f"{sha256_of(path)}  {os.path.basename(path)}")
    return "\n".join(lines) + ("\n" if lines else "")


def write_checksums(paths, out_path):
    """Write a SHA256SUMS file covering ``paths``. Returns its text."""
    text = checksums_text(paths)
    with open(out_path, "w", encoding="utf-8") as fh:
        fh.write(text)
    return text


def verify_checksums(directory, text):
    """Check every file named in a checksum list inside a directory.

    Returns {name: True/False}. A listed file that is missing or
    whose digest differs is False; nothing is deleted here.
    """
    results = {}
    for name, expected in sorted(parse_checksums(text).items()):
        path = os.path.join(directory, name)
        results[name] = os.path.isfile(path) and sha256_of(path) == expected
    return results


# ----------------------------------------------------------------------
# Staged install with rollback.
#
# Layout inside the install directory DeskDora owns:
#   <install_dir>/...            the running version's files
#   <install_dir>/.deskdora-version.json
#   <install_dir>/.deskdora-backup/<version>/...   previous version
# Staging lives elsewhere (the data directory): staging/<version>/
# holds the verified package plus manifest.json. Installing moves
# the current files into the backup slot first, so a failed or
# regretted install can always go back.
# ----------------------------------------------------------------------

VERSION_FILE = ".deskdora-version.json"
BACKUP_DIR = ".deskdora-backup"
MANIFEST_FILE = "manifest.json"


def stage_update(
    asset,
    checksum_text,
    staging_dir,
    version,
    current_version=None,
    timeout=60.0,
    opener=None,
):
    """Download, verify and stage one release package.

    Refuses anything the release checksum file does not cover
    (download_and_verify enforces that) and refuses a version that
    is not newer than the running one, so staging can never be a
    silent downgrade. Returns the manifest dict; nothing is
    installed yet.
    """
    version = str(version or "").lstrip("v")
    new_tuple = parse_version(version)
    if new_tuple is None:
        raise UpdateError(f"cannot parse update version {version!r}")
    current_tuple = parse_version(current_version or __version__)
    if current_tuple is not None and new_tuple <= current_tuple:
        raise UpdateError(
            f"{version} is not newer than the running version; refusing to stage it as an update"
        )
    target_dir = os.path.join(staging_dir, version)
    os.makedirs(target_dir, exist_ok=True)
    result = download_and_verify(asset, checksum_text, target_dir, timeout=timeout, opener=opener)
    manifest = {
        "checksum_file_sha256": hashlib.sha256(str(checksum_text).encode()).hexdigest(),
        "trust_note": TRUST_NOTE,
        "version": version,
        "previous_version": current_version or __version__,
        "asset": os.path.basename(result["path"]),
        "sha256": result["sha256"],
        "staged_at": datetime.now(timezone.utc).isoformat(),
        "path": result["path"],
    }
    with open(os.path.join(target_dir, MANIFEST_FILE), "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, indent=2)
    return manifest


def verify_staged(manifest, checksum_text=None):
    """Re-hash a staged package. When checksum_text is given, the
    manifest must also match that release checksum file, so a
    tampered staging manifest cannot verify itself."""
    path = str((manifest or {}).get("path") or "")
    expected = str((manifest or {}).get("sha256") or "")
    if not path or not os.path.isfile(path):
        raise UpdateError("the staged update package is missing")
    if sha256_of(path) != expected:
        raise UpdateError(
            "the staged update no longer matches its checksum; "
            "download it again instead of installing it"
        )
    if checksum_text is not None:
        name = os.path.basename(path)
        if parse_checksums(checksum_text).get(name) != expected:
            raise UpdateError("staged manifest does not match the release checksum file")
        if (
            manifest.get("checksum_file_sha256")
            and manifest["checksum_file_sha256"]
            != hashlib.sha256(str(checksum_text).encode()).hexdigest()
        ):
            raise UpdateError("staged manifest was made from a different checksum file")
    return True


def _safe_members(names, dest_dir):
    """Yield (name, destination) refusing paths that escape dest."""
    dest_root = os.path.realpath(dest_dir)
    for name in names:
        dest = os.path.realpath(os.path.join(dest_root, name))
        if dest != dest_root and not dest.startswith(dest_root + os.sep):
            raise UpdateError(f"update package contains an unsafe path: {name!r}")
        yield name, dest


def _extract_package(package_path, dest_dir):
    """Unpack a .zip/.tar.gz update, or copy a single-file build."""
    lower = package_path.lower()
    if lower.endswith(".zip"):
        with zipfile.ZipFile(package_path) as archive:
            members = [m for m in archive.infolist() if not m.is_dir()]
            if len(members) > MAX_EXTRACT_MEMBERS:
                raise UpdateError("update package has too many files")
            names = [m.filename for m in members]
            if len(set(names)) != len(names):
                raise UpdateError("update package contains duplicate file names")
            if sum(m.file_size for m in members) > MAX_EXTRACT_BYTES:
                raise UpdateError("update package expands too large")
            total = 0
            for member, dest in _safe_members(names, dest_dir):
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                with archive.open(member) as src, open(dest, "wb") as out:
                    while True:
                        chunk = src.read(1024 * 1024)
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > MAX_EXTRACT_BYTES:
                            raise UpdateError("update package expands too large")
                        out.write(chunk)
    elif lower.endswith((".tar.gz", ".tgz")):
        with tarfile.open(package_path, "r:gz") as archive:
            members = [m for m in archive.getmembers() if m.isfile()]
            if len(members) > MAX_EXTRACT_MEMBERS:
                raise UpdateError("update package has too many files")
            names = [m.name for m in members]
            if len(set(names)) != len(names):
                raise UpdateError("update package contains duplicate file names")
            if sum(m.size for m in members) > MAX_EXTRACT_BYTES:
                raise UpdateError("update package expands too large")
            total = 0
            for member, dest in _safe_members(names, dest_dir):
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                src = archive.extractfile(member)
                if src is None:
                    raise UpdateError(f"cannot read {member.name} from the update")
                with src, open(dest, "wb") as out:
                    while True:
                        chunk = src.read(1024 * 1024)
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > MAX_EXTRACT_BYTES:
                            raise UpdateError("update package expands too large")
                        out.write(chunk)
    elif lower.endswith((".deb", ".dmg", ".msi", ".pkg")):
        raise UpdateError(
            "system packages install through the operating system, "
            "not in place; use the install command shown for the "
            "verified download"
        )
    else:
        dest = os.path.join(dest_dir, os.path.basename(package_path))
        shutil.copyfile(package_path, dest)
        shutil.copymode(package_path, dest)


def _move_tree_contents(src_dir, dest_dir, skip=()):
    os.makedirs(dest_dir, exist_ok=True)
    for name in os.listdir(src_dir):
        if name in skip:
            continue
        shutil.move(os.path.join(src_dir, name), os.path.join(dest_dir, name))


def _clear_tree_contents(directory, skip=()):
    for name in os.listdir(directory):
        if name in skip:
            continue
        path = os.path.join(directory, name)
        if os.path.isdir(path) and not os.path.islink(path):
            shutil.rmtree(path)
        else:
            os.unlink(path)


def installed_version(install_dir):
    """Version recorded in the install directory, or "" if none."""
    try:
        with open(os.path.join(install_dir, VERSION_FILE), encoding="utf-8") as fh:
            return str(json.load(fh).get("version") or "")
    except (OSError, ValueError, AttributeError):
        return ""


def _write_version_file(install_dir, version, previous=""):
    with open(os.path.join(install_dir, VERSION_FILE), "w", encoding="utf-8") as fh:
        json.dump(
            {
                "version": version,
                "previous_version": previous,
                "installed_at": datetime.now(timezone.utc).isoformat(),
            },
            fh,
            indent=2,
        )


def install_staged(manifest, install_dir, confirm=False):
    """Install a staged, verified update. Explicit confirm required.

    The current install is moved to the backup slot first. If
    unpacking fails, the backup is restored before the error is
    raised, so the install directory is never left half-updated.
    The caller restarts DeskDora afterwards; this function does
    not exec anything.
    """
    if confirm is not True:
        raise UpdateError(
            "installing an update needs an explicit user action; nothing was installed"
        )
    verify_staged(manifest)
    os.makedirs(install_dir, exist_ok=True)
    previous = installed_version(install_dir) or str(manifest.get("previous_version") or "previous")
    backup_dir = os.path.join(install_dir, BACKUP_DIR, previous)
    if os.path.isdir(backup_dir):
        shutil.rmtree(backup_dir)
    _move_tree_contents(install_dir, backup_dir, skip=(BACKUP_DIR,))
    try:
        _extract_package(str(manifest["path"]), install_dir)
    except BaseException:
        _clear_tree_contents(install_dir, skip=(BACKUP_DIR,))
        _move_tree_contents(backup_dir, install_dir)
        raise
    _write_version_file(install_dir, str(manifest["version"]), previous=previous)
    return {
        "version": str(manifest["version"]),
        "previous_version": previous,
        "backup_dir": backup_dir,
        "restart_required": True,
    }


def rollback(install_dir, confirm=False):
    """Restore the backed-up previous version. Confirm required."""
    if confirm is not True:
        raise UpdateError("rolling back needs an explicit user action; nothing was changed")
    backup_root = os.path.join(install_dir, BACKUP_DIR)
    candidates = []
    if os.path.isdir(backup_root):
        # "<version>-replaced" holds the version a rollback moved
        # aside, kept for manual recovery; it is not a rollback
        # target itself.
        candidates = [
            name
            for name in os.listdir(backup_root)
            if not name.endswith("-replaced") and os.path.isdir(os.path.join(backup_root, name))
        ]
    if not candidates:
        raise UpdateError("no previous version is kept to roll back to")
    # Newest backup wins when several are kept.
    candidates.sort(key=lambda name: os.path.getmtime(os.path.join(backup_root, name)))
    previous = candidates[-1]
    backup_dir = os.path.join(backup_root, previous)
    current = installed_version(install_dir) or "current"
    aside = os.path.join(backup_root, f"{current}-replaced")
    if os.path.isdir(aside):
        shutil.rmtree(aside)
    _move_tree_contents(install_dir, aside, skip=(BACKUP_DIR,))
    try:
        _move_tree_contents(backup_dir, install_dir)
    except BaseException:
        _clear_tree_contents(install_dir, skip=(BACKUP_DIR,))
        _move_tree_contents(aside, install_dir)
        raise
    shutil.rmtree(backup_dir, ignore_errors=True)
    if not installed_version(install_dir):
        _write_version_file(install_dir, previous)
    return {"version": previous, "replaced_version": current, "restart_required": True}


def relaunch_argv(executable=None, args=()):
    """Argv to restart DeskDora after an install or rollback."""
    exe = str(executable or sys.argv[0] or "deskdora")
    return [exe] + [str(arg) for arg in args]


def relaunch(argv, spawner=None):
    """Start the replacement process. Spawner is injectable for tests;
    the default detaches and returns the new process object."""
    if spawner is not None:
        return spawner(list(argv))
    import subprocess

    return subprocess.Popen(
        list(argv),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


# ----------------------------------------------------------------------
# Launch at login, per platform. Planning is pure; applying writes
# one well-known file (Linux, macOS) or one registry value (Windows,
# through an injectable runner so tests never touch a real registry).
# ----------------------------------------------------------------------


def _checked_executable(executable, platform=""):
    exe = str(executable or "")
    if str(platform).lower().startswith("win"):
        absolute = bool(re.match(r"^[A-Za-z]:[\\/]", exe))
    else:
        absolute = os.path.isabs(exe)
    if not absolute or any(char in exe for char in "\n\r\x00"):
        raise UpdateError("launch at login needs an absolute executable path")
    return exe


def login_item_plan(platform, executable, enabled=True, home=None):
    """Describe the launch-at-login change without making it."""
    exe = _checked_executable(executable, platform)
    home = home or os.path.expanduser("~")
    platform = str(platform or "").lower()
    if platform.startswith("linux"):
        path = os.path.join(home, ".config", "autostart", "deskdora.desktop")
        content = (
            "[Desktop Entry]\n"
            "Type=Application\n"
            "Name=DeskDora\n"
            "Comment=Desktop agent\n"
            f'Exec="{exe}"\n'
            "Terminal=false\n"
            "X-GNOME-Autostart-enabled=true\n"
        )
        return {
            "platform": "linux",
            "enabled": bool(enabled),
            "path": path,
            "content": content if enabled else "",
            "argv": [],
        }
    if platform.startswith(("darwin", "macos", "mac")):
        path = os.path.join(home, "Library", "LaunchAgents", "com.deskdora.agent.plist")
        content = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<plist version="1.0">\n<dict>\n'
            "  <key>Label</key><string>com.deskdora.agent</string>\n"
            "  <key>ProgramArguments</key>\n  <array>\n"
            f"    <string>{_xml_escape(exe)}</string>\n  </array>\n"
            "  <key>RunAtLoad</key><true/>\n"
            "</dict>\n</plist>\n"
        )
        return {
            "platform": "macos",
            "enabled": bool(enabled),
            "path": path,
            "content": content if enabled else "",
            "argv": [],
        }
    if platform.startswith(("win", "windows")):
        key = (
            r"HKCU\Software\Microsoft\Windows\CurrentVersion"
            r"\Run"
        )
        if enabled:
            argv = [
                "reg",
                "add",
                key,
                "/v",
                "DeskDora",
                "/t",
                "REG_SZ",
                "/d",
                f'"{exe}"',
                "/f",
            ]
        else:
            argv = ["reg", "delete", key, "/v", "DeskDora", "/f"]
        return {
            "platform": "windows",
            "enabled": bool(enabled),
            "path": key,
            "content": "",
            "argv": argv,
        }
    raise UpdateError(f"launch at login is not known for {platform!r}")


def apply_login_item(plan, runner=None):
    """Apply a login_item_plan. Returns the plan, applied."""
    if plan["argv"]:
        if runner is None:
            import subprocess

            def runner(argv):
                return subprocess.run(argv, check=True, capture_output=True, text=True)

        runner(list(plan["argv"]))
    elif plan["enabled"]:
        os.makedirs(os.path.dirname(plan["path"]), exist_ok=True)
        with open(plan["path"], "w", encoding="utf-8") as fh:
            fh.write(plan["content"])
    else:
        _remove(plan["path"])
    return {**plan, "applied": True}


def set_launch_at_login(platform, executable, enabled, home=None, runner=None):
    """Plan and apply a launch-at-login change in one call."""
    return apply_login_item(
        login_item_plan(platform, executable, enabled, home=home), runner=runner
    )
