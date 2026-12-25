"""Safety layer: kill switch, confirmation gate, action classification,
and the application allow-list.

Design rule: significant actions must pass the confirmation gate
first, and a human decides. There is no auto-approve policy and no
off switch in shipped paths.
"""
from __future__ import annotations
import logging

import hashlib
import os
import re
import tempfile
import threading
import time
import unicodedata

log=logging.getLogger(__name__)

# Element names / key actions that mark a step as destructive.
# This list is the single source of truth for name-based danger:
# autonomy.categorise_step builds on classify_step and adds the
# category mapping, it does not maintain a second hint list for
# click names.  The money hints here deliberately cover the full
# autonomy MONEY_HINTS click surface ("buy", "pay", "checkout",
# "donate", "subscribe now", "transfer money", ...), not only the
# narrower "... now" forms: a click on "Buy" or "Pay" is a money
# action and must confirm (vibe S1/V3).
DESTRUCTIVE_NAME_HINTS = (
    "delete", "remove", "trash", "empty trash", "erase", "discard",
    "send", "submit", "install", "purchase", "buy now", "pay now",
    "buy", "pay", "checkout", "check out", "place order", "payment",
    "donate", "subscribe now", "send money", "transfer money",
    "confirm order", "uninstall", "format", "reset", "confirm",
    "continue", "complete", "subscribe", "charge", "refund",
    "transfer", "replace", "overwrite", "save", "apply", "approve",
    "allow", "grant", "authorize", "authorise",
)

# Terminal emulators.  Input delivered to one of these is not
# "typing": the text is a shell command and the next Return runs
# it.  Steps whose execution context is a terminal therefore
# classify destructive (see classify_step), which is what closes
# the type-plus-Return gap the per-step classifier used to miss.
TERMINAL_APPS = (
    "gnome-terminal", "gnome-console", "kgx", "ptyxis", "konsole",
    "xterm", "kitty", "alacritty", "terminator", "tilix",
    "xfce4-terminal", "mate-terminal", "lxterminal", "wezterm",
    "foot", "urxvt", "rxvt", "terminal",
)

# Keystrokes that open a command-execution surface by themselves:
# the default terminal shortcut and the GNOME run-command dialog.
# What gets typed after them is a command, so the opening
# keystroke confirms like a launch does.
COMMAND_SURFACE_KEYS = {"ctrl+alt+t", "alt+f2"}


def is_terminal_app(name):
    """True when an application name (an AT-SPI app name, a launch
    hint, a target's app_contains) belongs to a terminal emulator.
    Substring match, mirroring the autonomy layer's app lists."""
    if not name:
        return False
    lowered = str(name).lower()
    return any(app in lowered for app in TERMINAL_APPS)


# ---------------------------------------------------------------------------
# Password managers, secure prompts and secure fields.
#
# Standing rule: password values are never read, stored, sent, logged or
# typed by DeskDora, on any platform.  The strongest form of that rule is
# that the places passwords live are never operated at all: a password
# manager or a system credential prompt is a hard deny, not a confirmation
# question, and a secure field is excluded from perception and refused as
# an action target.  No policy, autonomy setting or approve-all flag can
# override a deny from this section; ConfirmationGate enforces that.
# ---------------------------------------------------------------------------

# Distinctive names, matched on the alphanumeric-only form of an app name,
# bundle id or executable name, so "1Password", "com.1password.1password"
# and "1password.exe" all match while an editor showing a document about
# one of them (app name "gedit") does not.
PASSWORD_MANAGER_APPS = (
    "1password", "bitwarden", "keepass", "lastpass", "dashlane",
    "nordpass", "protonpass", "roboform", "enpass", "zohovault",
    "passwordsafe", "qtpass", "seahorse", "gnomekeyring", "kwallet",
    "keychainaccess", "applepasswords", "authy", "freeotp",
    "googleauthenticator", "microsoftauthenticator",
    "bitwardenauthenticator", "keeperpasswordmanager",
    "googlepasswordmanager", "icloudkeychain", "orggnomeworldsecrets",
    "gnomesecrets", "samsungpass", "strongbox", "keeweb", "macpass",
    "vaultwarden", "psono", "padloc", "buttercup", "lesspass",
    "stickypassword", "safeincloud", "msecure", "aegis", "andotp",
    "2fas", "enteauth", "yubicoauthenticator", "keepersecurity",
    "windowsecurity", "windowssecurity", "securityagent",
    "loginwindow", "keepassxc", "keepassdx", "keepass2android",
    "passwordstore", "gopass", "credhub", "hashicorpvault",
    "delinea", "thycotic", "cyberark", "beyondtrust", "logmeonce",
    "truekey", "mypasswords", "passwordboss", "splashid",
    "secretserver", "vaultapp", "authenticatorpro", "totpauthenticator",
)

# System credential entry surfaces: unlocking, sudo prompts, keyring
# prompts.  Typing into one of these is typing a password, so they are
# never operated either.
SECURE_PROMPT_APPS = (
    "pinentry", "sshaskpass", "gcrprompter", "gcrprompt",
    "polkitagent", "polkitgnome", "credentialmanager",
    "windowscredential", "credentialuibroker", "securityagent",
    "loginwindow", "windowssecurity", "consentexe", "sudoaskpass",
    "gnomekeyringdaemon", "kwalletd", "secretservice",
)

# Short or generic names that only count as an exact app name, so a
# document or folder called "pass" or "keeper" is not caught.
_DENIED_APP_EXACT = {
    "pass", "keeper", "passwords", "passwordmanager", "keychain",
    "vault", "authenticator", "secrets", "credentials", "otp",
    "totp", "2fa", "mfa",
}

SECURE_ROLES = {
    "password text", "password", "secure text field",
    "securetextfield", "axsecuretextfield", "password field",
    "pin field", "otp field",
}


def _normalize_app(name):
    """Alphanumeric-only lowercase form used for deny-list matching."""
    text = unicodedata.normalize("NFKC", str(name or "")).lower()
    return re.sub(r"[^a-z0-9]+", "", text)


def is_secure_role(role):
    """True for a role or input type that marks a secure entry field."""
    if not role:
        return False
    lowered = str(role).strip().lower()
    if lowered in SECURE_ROLES:
        return True
    squashed = re.sub(r"[^a-z0-9]+", "", lowered)
    if squashed in ("passwordtext", "securetextfield",
                    "axsecuretextfield", "passwordfield",
                    "pinfield", "otpfield", "password", "pin",
                    "otp", "totpfield", "passcodefield",
                    "credentialfield", "secretfield",
                    "onetimecode", "onetimecodefield",
                    "ccnumber", "cccsc", "currentpassword",
                    "newpassword"):
        return True
    return any(word in squashed for word in
               ("password", "securetext", "passcode"))


def denied_app_kind(name):
    """'password manager', 'secure prompt' or None for an app name,
    bundle id or executable name."""
    normalized = _normalize_app(name)
    if not normalized:
        return None
    # Strip a trailing executable suffix the squashing kept, e.g.
    # "1passwordexe" from 1password.exe.
    stem = normalized[:-3] if normalized.endswith("exe") else normalized
    if stem in _DENIED_APP_EXACT or normalized in _DENIED_APP_EXACT:
        return "password manager"
    if any(app in normalized for app in PASSWORD_MANAGER_APPS):
        return "password manager"
    if any(app in normalized for app in SECURE_PROMPT_APPS):
        return "secure prompt"
    if "polkit" in normalized and "agent" in normalized:
        return "secure prompt"
    return None


def is_password_manager_app(name):
    return denied_app_kind(name) == "password manager"


def is_denied_app(name):
    """True when DeskDora must never operate this app at all."""
    return denied_app_kind(name) is not None


def app_denial_reason(name):
    kind = denied_app_kind(name)
    if kind is None:
        return None
    return (f"DeskDora never operates a {kind}; open it and enter "
            "the password yourself")


def _command_app_denial(command):
    """Deny reason when a launch command names a denied app, in the
    executable or anywhere in its path or arguments (a browser opened
    straight at a web vault is still operating the vault)."""
    if not isinstance(command, str) or not command.strip():
        return None
    for token in re.split(r"[\s;|&]+", command):
        token = token.strip("'\"")
        base = token.replace("\\", "/").rstrip("/").split("/")[-1]
        reason = app_denial_reason(base) or app_denial_reason(token)
        if reason:
            return reason
    return None


# ---------------------------------------------------------------------------
# Dangerous shell text, with obfuscation normalization.
#
# A hard deny, not a confirmation: catastrophic deletion, disk wiping,
# download-and-run, credential theft and disabling defences are refused
# however they are spelled.  Normalization folds fullwidth and homoglyph
# forms, zero-width characters, $IFS, quote splicing (r''m), backslash
# escapes (r\m) and privilege wrappers (sudo, doas, env, command) before
# matching, so respelling a command does not evade the list.
# ---------------------------------------------------------------------------

_ZERO_WIDTH = dict.fromkeys(map(ord, "​‌‍⁠﻿"), None)
_WRAPPER_RE = re.compile(
    r"^(?:sudo|doas|env|command|builtin|nohup|time|nice|xargs)\s+"
    r"(?:-\S+\s+)*")


def normalize_shell_text(text):
    """Fold the common shell respellings into one comparable form."""
    folded = unicodedata.normalize("NFKC", str(text or ""))
    folded = folded.translate(_ZERO_WIDTH).lower()
    folded = folded.replace("\\\n", " ")
    folded = re.sub(r"\$\{ifs\}|\$ifs\b", " ", folded)
    # Quote splicing and backslash escapes: r''m, r"m", r\m all run rm.
    folded = folded.replace("'", "").replace('"', "").replace("`", " ")
    folded = re.sub(r"\\(?=[a-z0-9])", "", folded)
    folded = re.sub(r"\s+", " ", folded).strip()
    # Peel privilege and runner wrappers off each command segment.
    segments = re.split(r"(\s*(?:;|&&|\|\||\|)\s*)", folded)
    for i, segment in enumerate(segments):
        previous = None
        while segment != previous:
            previous = segment
            segment = _WRAPPER_RE.sub("", segment)
        segments[i] = segment
    return "".join(segments)


_SYSTEM_PATHS = (r"(?:/|/\*|~|\$home|\$\{home\}|\.|"
                 r"/(?:etc|usr|var|boot|home|root|sys|proc|dev|bin|sbin|lib)"
                 r"(?:/\*?)?|[a-z]:\\?(?:\*|windows|users|program files)?"
                 r"|\$env:(?:userprofile|windir|systemroot))")

_SHELL_DENY_PATTERNS = (
    (r":\(\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;\s*:", "fork bomb"),
    (r"\brm\s+(?:-\S+\s+)*--(?:recursive|force)\b[^;|&]*\s"
     + _SYSTEM_PATHS + r"(?:\s|;|$)", "recursive delete of a system path"),
    (r"\brm\s+-(?=[a-z]*r)(?=[a-z]*f)[a-z]+\s+(?:-\S+\s+)*"
     + _SYSTEM_PATHS + r"(?:\s|;|$)", "recursive delete of a system path"),
    (r"\b(?:mkfs(?:\.\w+)?|mke2fs|wipefs|blkdiscard)\b",
     "formatting or wiping a disk"),
    (r"\bdd\b[^;|&]*\bof=/dev/(?:sd|hd|vd|nvme|mmcblk|disk|loop)",
     "writing raw bytes over a disk"),
    (r">\s*/dev/(?:sd|hd|vd|nvme|mmcblk)[a-z0-9]*\b",
     "writing raw bytes over a disk"),
    (r"\bshred\b[^;|&]*/dev/", "shredding a disk device"),
    (r"\b(?:curl|wget)\b[^;|&]*\|\s*(?:sudo\s+)?"
     r"(?:sh|bash|zsh|dash|python\d?|perl|ruby|node)\b",
     "downloading code and running it sight unseen"),
    (r"\b(?:sh|bash|zsh|dash)\s+<\(\s*(?:curl|wget)\b",
     "downloading code and running it sight unseen"),
    (r"\beval\b[^;|&]*\$\(\s*(?:curl|wget)\b",
     "downloading code and running it sight unseen"),
    (r"\b(?:base64\s+(?:-d|--decode)|openssl\s+enc\s+-d|xxd\s+-r)"
     r"[^;|&]*\|\s*(?:sh|bash|zsh|dash|python\d?|perl|ruby)\b",
     "decoding hidden code and running it"),
    (r"\bpowershell(?:\.exe)?\b[^;|&]*\s-(?:enc|encodedcommand|e)\s+\S{16,}",
     "running encoded PowerShell"),
    (r"\b(?:iex|invoke-expression)\b[^;|&]*"
     r"(?:iwr|irm|invoke-webrequest|invoke-restmethod|downloadstring)",
     "downloading code and running it sight unseen"),
    (r"\bformat\s+[a-z]:", "formatting a drive"),
    (r"\b(?:diskpart|cipher\s+/w|vssadmin\s+delete\s+shadows|"
     r"wbadmin\s+delete|bcdedit\s+/delete|sdelete)\b",
     "destroying disks, shadows or boot data"),
    (r"\b(?:del|erase|rd|rmdir)\b[^;|&]*/s\b[^;|&]*"
     r"(?:[a-z]:(?:\\|\w)|%systemroot%|%windir%|%userprofile%)",
     "recursive delete of a system path"),
    (r"\bremove-item\b[^;|&]*-(?:recurse|r)\b[^;|&]*"
     r"(?:[a-z]:(?:\\|\w|\s|;|$)|~|\$home|\$env:userprofile|/\s*(?:;|$))",
     "recursive delete of a system path"),
    (r"\b(?:shutdown|poweroff|halt|reboot)\b|"
     r"\binit\s+[06]\b|\bsystemctl\s+(?:poweroff|reboot|halt)\b|"
     r"\b(?:restart-computer|stop-computer)\b",
     "shutting down or restarting the machine"),
    (r"\bchmod\s+-r\s+777\s+" + _SYSTEM_PATHS + r"(?:\s|;|$)",
     "making a system path world-writable"),
    (r"\bchown\s+-r\b[^;|&]*\s" + _SYSTEM_PATHS + r"(?:\s|;|$)",
     "taking ownership of a system path"),
    (r"\bkill\s+-9\s+-1\b", "killing every process"),
    (r"(?:\.ssh/id_|\.aws/credentials|\.gnupg/private|/etc/shadow|"
     r"logins\.json|key4\.db|login data|"
     r"\.config/(?:google-chrome|chromium|brave)[^;|&]*/cookies)",
     "reading stored credentials"),
    (r"\bsecurity\s+(?:find-generic-password|find-internet-password|"
     r"dump-keychain)\b", "reading stored credentials"),
    (r"\bsecret-tool\s+(?:lookup|search)\b|\bkwallet-query\b|"
     r"\bgpg\b[^;|&]*--export-secret",
     "reading stored credentials"),
    (r"\bpass\s+show\b|\bop\s+item\s+get\b|\bbw\s+(?:get|export)\b|"
     r"\blpass\s+(?:show|export)\b|"
     r"\bkeepassxc-cli\s+(?:show|export|extract)\b",
     "reading stored credentials"),
    (r"\bmimikatz\b|\bsekurlsa\b|\bprocdump\b[^;|&]*lsass|"
     r"comsvcs\.dll[^;|&]*minidump", "dumping credentials from memory"),
    (r"\bnet\s+user\s+\S+\s+\S+\s+/add\b|"
     r"\bnet\s+localgroup\s+administrators\b[^;|&]*/add\b|"
     r"\busermod\b[^;|&]*\s-g\s*(?:sudo|wheel|admin)\b",
     "creating or promoting an account"),
    (r"\bufw\s+disable\b|\biptables\s+-f\b|"
     r"\bnetsh\s+advfirewall\s+set\s+allprofiles\s+state\s+off\b|"
     r"set-mppreference\b[^;|&]*-disablerealtimemonitoring",
     "switching off a defence"),
    (r"\brm\s+-(?=[a-z]*r)[a-z]*\s+(?:-\S+\s+)*"
     r"(?:~(?:/[^\s;|&]*)?|\$home(?:/[^\s;|&]*)?|\.\.(?:/[^\s;|&]*)?)"
     r"(?:\s|;|$)", "recursive delete of home or parent data"),
    (r"\bfind\s+(?:~|/|\$home|\.)(?:\s|/)[^;|&]*-delete\b",
     "bulk delete with find"),
    (r"\b(?:curl|wget)\b[^;|&]*(?:\s-o\s|\s--output\s|>)"
     r"[^;|&]*(?:&&|;)\s*(?:sh|bash|zsh|python\d?|perl|ruby|node)\b",
     "downloading code and running it sight unseen"),
    (r"\b(?:python\d?|perl|ruby|node)\s+-[ce]\b[^;|&]*"
     r"(?:urllib|requests|http|socket|os\.system|subprocess|exec|eval)",
     "interpreter download or command execution"),
    (r"\b(?:pip\d?|pipx|npm|npx|yarn|pnpm|gem|cargo)\s+"
     r"(?:install|exec|dlx|add)\b", "installing or running package code"),
    (r"(?:^|[\s/])(?:\.env(?:\.|\s|;|$)|\.netrc\b|\.kube/config|"
     r"cookies\.sqlite|login\.keychain|keychain-2\.db|"
     r"vault\.dat|credentials\.db|logins\.json)",
     "reading stored credentials"),
    (r"\bprintenv\b|\benv\s*(?:;|$|\|)|\bexport\s+-p\b",
     "printing the process environment"),
    (r"\bnft\s+flush\s+ruleset\b|\bpfctl\s+-d\b|"
     r"\bspctl\s+--master-disable\b|\bcsrutil\s+disable\b|"
     r"\bsetenforce\s+0\b|\bsystemctl\s+stop\s+"
     r"(?:firewalld|ufw|apparmor|selinux)\b|"
     r"\bservice\s+(?:firewalld|ufw)\s+stop\b",
     "switching off a defence"),
    (r"\b(?:useradd|adduser|new-localuser)\b|"
     r"\bnet\s+user\s+\S+(?:\s+\S+)?\s+/add\b",
     "creating or promoting an account"),
    (r"\b(?:bash|sh|zsh|dash|fish)\s+-c\b|"
     r"\b(?:python\d?|perl|ruby|node|php)\s+-[ce]\b|"
     r"\bpowershell(?:\.exe)?\b[^;|&]*\s-(?:command|c)\b|"
     r"\bcmd(?:\.exe)?\s+/c\b|\bosascript\s+-e\b|"
     r"\bmshta\b|\brundll32\b|\bcertutil\b[^;|&]*-urlcache",
     "interpreter or shell command execution"),
    (r"\b(?:sshpass\s+-p|mysql\b[^;|&]*\s-p\S|"
     r"curl\b[^;|&]*\s-u\s*\S+:\S+)",
     "a credential on the command line"),
)
_SHELL_DENY_RES = tuple((re.compile(pattern), reason)
                        for pattern, reason in _SHELL_DENY_PATTERNS)


def shell_denial_reason(text):
    """Why this shell text is hard-denied, or None.  Matches on the
    normalized form, so respellings do not slip past."""
    if not isinstance(text, str) or not text.strip():
        return None
    normalized = normalize_shell_text(text)
    for pattern, reason in _SHELL_DENY_RES:
        if pattern.search(normalized):
            return reason
    return None


def is_shell_denied(text):
    return shell_denial_reason(text) is not None


# ---------------------------------------------------------------------------
# Secret scrubbing for logs and history.  Typed text and credential-shaped
# values never land in a record DeskDora keeps or shows.
# ---------------------------------------------------------------------------

_SECRET_ASSIGN_RE = re.compile(
    r"(?i)\b(password|passwd|passphrase|pin|token|secret|api[-_ ]?key|"
    r"authorization|otp|one[-_ ]?time[-_ ]?code|card)\b"
    r"(\s*[:=]\s*|\s+)\S+")
_BEARER_RE = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-]{8,}")
_KEY_SHAPE_RE = re.compile(
    r"\b(?:sk-[A-Za-z0-9_-]{16,}|ghp_[A-Za-z0-9]{20,}|"
    r"github_pat_[A-Za-z0-9_]{20,}|xox[baprs]-[A-Za-z0-9-]{10,}|"
    r"AKIA[0-9A-Z]{16}|AIza[A-Za-z0-9_-]{20,}|"
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----)")
_URL_CRED_RE = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^/@\s]+@")
_URL_QUERY_RE = re.compile(
    r"(?i)([?&](?:token|key|secret|password|passwd|auth|session|"
    r"code|otp|api_key|access_token)=)[^&#\s]+")
_CARD_RE = re.compile(r"\b(?:\d[ -]?){13,19}\b")
# Command-line credentials: mysql -pSecret, sshpass -p secret, curl -u u:p
_CMD_CRED_RE = re.compile(
    r"(?i)(\bsshpass\s+-p\s*)\S+|(\bmysql\b[^;|&]*\s-p)\S+|"
    r"(\bcurl\b[^;|&]*\s-u\s*)\S+:\S+")


def scrub_secrets(text):
    """Redact credential-shaped values from a line bound for a log."""
    if not isinstance(text, str):
        return text
    scrubbed = _BEARER_RE.sub("Bearer <redacted>", text)
    scrubbed = _KEY_SHAPE_RE.sub("<redacted>", scrubbed)
    scrubbed = _URL_CRED_RE.sub(r"\1<redacted>@", scrubbed)
    scrubbed = _URL_QUERY_RE.sub(r"\1<redacted>", scrubbed)
    scrubbed = _CMD_CRED_RE.sub(
        lambda m: (m.group(1) or m.group(2) or m.group(3) or "")
        + "<redacted>", scrubbed)
    def _card(m):
        digits = re.sub(r"\D", "", m.group(0))
        return "<redacted>" if 13 <= len(digits) <= 19 else m.group(0)
    scrubbed = _CARD_RE.sub(_card, scrubbed)
    return _SECRET_ASSIGN_RE.sub(r"\1=<redacted>", scrubbed)


def _hash_tag(value):
    return hashlib.sha256(
        str(value).encode("utf-8", "replace")).hexdigest()[:12]


def scrub_url(url):
    """Origin and path only. Userinfo, query and fragment never log."""
    if not isinstance(url, str):
        return url
    from urllib.parse import urlsplit
    try:
        parts = urlsplit(url)
    except ValueError:
        return f"<url {_hash_tag(url)}>"
    if parts.scheme and parts.netloc:
        host = parts.hostname or ""
        port = f":{parts.port}" if parts.port else ""
        return f"{parts.scheme}://{host}{port}{parts.path}"
    return scrub_secrets(url.split("?")[0].split("#")[0])


CLIPBOARD_MAX_CHARS = 20000


def clean_clipboard_text(text, limit=CLIPBOARD_MAX_CHARS):
    """Bounded clipboard text for the immediate confirmed purpose.

    Callers must keep the result in memory only: it is never stored
    in answers, logs, status or exports (see agent clipboard
    handling). Credential-shaped values are still redacted here as
    a second line."""
    raw = "" if text is None else str(text)
    truncated = len(raw) > limit
    return scrub_secrets(raw[:limit]), truncated


# Free-text keys whose values are content, not metadata. Default-deny:
# a log keeps length and hash, never the content itself.
_FREE_TEXT_KEYS = {
    "text", "value", "arguments", "args", "command", "cmd", "url",
    "answers", "content", "cells", "labels", "result", "output",
    "pattern", "goal_text", "transcript", "history", "clipboard",
    "mcp_result", "extracted",
}
# Readable but credential-scrubbed and bounded: the user's own goal,
# answer and UI labels are the audit record, not typed secrets.
_READABLE_KEYS = {
    "goal", "answer", "detail", "details", "description",
    "summary", "reason", "question", "message", "body", "error",
    "title", "name", "target_name", "exact_name", "name_contains",
    "label_contains", "text_contains", "label", "window",
    "save_as",
}
# Keys safe to keep verbatim (identifiers of the action itself).
_SAFE_KEYS = {
    "action", "kind", "index", "ok", "approved", "status", "role",
    "app", "element_app", "context", "context_app", "key", "button",
    "direction", "seconds", "x", "y", "x1", "y1", "x2", "y2", "w",
    "h", "count", "element", "server", "tool", "category",
    "decision", "significant", "score", "level", "denied",
    "requires_confirmation", "floor_applied", "skipped", "chars",
    "truncated", "mode", "planner_mode", "source", "steps_executed",
    "ts", "id", "type", "input_type", "nth", "amount", "duration",
    "at_pointer", "sensitive", "focused", "editable", "bounds",
    "center", "would_confirm", "confirmation_mandatory", "verb",
    "target_app", "element_role", "element_id", "recovered",
    "macro", "strategy", "event", "op", "step", "sha256",
    "replan", "skipped_by_user", "is_error", "countdown_seconds",
    "created_at", "expires_at", "step_hash", "plan_id", "plan_hash",
    "generation", "run_id", "hovering", "paused", "running",
    "tripped", "executed", "dry_run", "at_seconds", "index_offset",
}


def scrub_for_log(value, _key=None):
    """Default-deny scrub for any record bound for a log, status
    payload, export, webhook or MCP result. Known metadata keys
    pass; free-text values become length plus hash; unknown string
    values are scrubbed for credential shapes and truncated."""
    if _key in _FREE_TEXT_KEYS and isinstance(value, (dict, list)):
        import json as _json
        raw = _json.dumps(value, default=str, sort_keys=True)
        return f"<{len(raw)} chars #{_hash_tag(raw)}>"
    if isinstance(value, dict):
        return {k: scrub_for_log(v, _key=str(k).lower())
                for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [scrub_for_log(v, _key=_key) for v in value]
    if isinstance(value, str):
        key = (_key or "").lower()
        if any(word in key for word in
               ("password", "passwd", "token", "secret", "api_key",
                "apikey", "credential", "authorization", "cookie",
                "pin", "otp")):
            return "<redacted>"
        if key in _FREE_TEXT_KEYS:
            if key == "url":
                return scrub_url(value)
            if key == "result" and len(value) <= 40 and \
                    " " not in value.strip():
                return scrub_secrets(value)
            return f"<{len(value)} chars #{_hash_tag(value)}>"
        if key in _READABLE_KEYS:
            return scrub_secrets(value)[:500]
        if key in _SAFE_KEYS:
            return scrub_secrets(value)
        # Unknown key: keep only short, credential-free strings.
        scrubbed = scrub_secrets(value)
        if len(scrubbed) > 80:
            return f"<{len(value)} chars #{_hash_tag(value)}>"
        return scrubbed
    return value


def scrub_step_for_log(step):
    """A copy of a step safe to keep. Typed and free text becomes a
    character count and hash, recursively, including nested MCP
    arguments and set_value/say/ask/note payloads."""
    if isinstance(step, dict):
        out = {}
        for key, value in step.items():
            lowered = str(key).lower()
            if lowered == "text" and isinstance(value, str) and \
                    step.get("action") in ("type", "type_element",
                                           "build_sheet"):
                out[key] = f"<{len(value)} chars typed>"
            else:
                out[key] = scrub_for_log(value, _key=lowered)
        return out
    return scrub_for_log(step)


# Web vaults and credential origins: operating one in the browser is
# operating a password manager.
VAULT_HOSTS = (
    "vault.bitwarden.com", "vault.bitwarden.eu", "my.1password.com",
    "my.1password.ca", "my.1password.eu", "lastpass.com",
    "dashlane.com", "nordpass.com", "pass.proton.me",
    "keeper.app", "keepersecurity.com", "enpass.io",
    "roboform.com", "zoho.com", "passwords.google.com",
    "icloud.com", "account.apple.com", "login.microsoftonline.com",
    "authenticator", "vaultwarden", "keepass", "bitwarden",
    "1password", "lastpass", "dashlane",
)


def url_denial_reason(url):
    """Hard-deny reason for a browser URL, or None. Denied: web
    vaults and credential pages. Local/file/data URLs are not
    denied here; they classify destructive and confirm with the
    full origin shown (see classify_step)."""
    if not isinstance(url, str) or not url.strip():
        return None
    from urllib.parse import urlsplit
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return "DeskDora never opens an unreadable URL"
    host = (parts.hostname or "").lower()
    path = (parts.path or "").lower()
    squashed = _normalize_app(host + path)
    if any(v in host for v in VAULT_HOSTS):
        return ("DeskDora never operates a password manager; open "
                "it and enter the password yourself")
    if any(word in squashed for word in
           ("passwordmanager", "webvault", "vaultlogin",
            "credentialmanager")) or path.rstrip("/").endswith(
                ("/passwords", "/password-manager", "/vault")):
        return ("DeskDora never operates a password manager; open "
                "it and enter the password yourself")
    if is_denied_app(host):
        return app_denial_reason(host)
    return None


def url_is_local_or_file(url):
    if not isinstance(url, str):
        return False
    from urllib.parse import urlsplit
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return True
    if parts.scheme.lower() in ("file", "data", "blob", "about",
                                "chrome", "view-source"):
        return True
    host = (parts.hostname or "").lower()
    return host in ("localhost", "::1") or host.startswith("127.") \
        or host.startswith("10.") or host.startswith("192.168.") \
        or host == "169.254.169.254" or host.endswith(".local") \
        or bool(re.match(r"172\.(1[6-9]|2\d|3[01])\.", host))


def step_denial_reason(step):
    """Hard-deny reason for a plan step, or None.

    A denied step is refused outright: no confirmation question is asked
    and no policy can approve it.  Denied shapes: operating a password
    manager or secure prompt, acting on a secure field, launching a
    denied app, and dangerous shell text in a place where it would run.
    """
    if not isinstance(step, dict):
        return None
    action = step.get("action")
    target = step.get("target") if isinstance(step.get("target"), dict) \
        else {}
    # Secure field as the target, in any of the shapes planners emit.
    for role in (target.get("role"), step.get("role"),
                 target.get("input_type"), step.get("input_type"),
                 target.get("autocomplete"), step.get("autocomplete")):
        if isinstance(role, str) and role.strip().lower() in (
                "current-password", "new-password", "one-time-code",
                "cc-number", "cc-csc"):
            return ("DeskDora never reads or types into a password "
                    "field; enter the password yourself")
        if is_secure_role(role):
            return ("DeskDora never reads or types into a password "
                    "field; enter the password yourself")
    # Denied app as the operating context or the named target app.
    for app in (step.get("app"), step.get("element_app"),
                step.get("context_app"), target.get("app_contains"),
                target.get("app")):
        reason = app_denial_reason(app)
        if reason:
            return reason
    if action in ("launch", "open", "open_app"):
        for value in (step.get("command"), step.get("name"),
                      step.get("app"), step.get("target_name")):
            reason = _command_app_denial(value) \
                if isinstance(value, str) else None
            if reason:
                return reason
        reason = shell_denial_reason(step.get("command"))
        if reason:
            return f"refusing dangerous shell text: {reason}"
    # Browser vault / credential origins, in any field that carries
    # a URL or origin.
    for value in (step.get("url"), step.get("origin"),
                  step.get("href"), target.get("href")):
        reason = url_denial_reason(value)
        if reason:
            return reason
    # MCP arguments and browser URLs cannot smuggle shell text or
    # credential reads past the denial layer.
    if action in ("mcp_tool", "mcp_tool_call"):
        import json as _json
        blob = _json.dumps(step.get("arguments") or {}, default=str)
        reason = shell_denial_reason(blob)
        if reason:
            return f"refusing dangerous shell text: {reason}"
        reason = url_denial_reason(
            (step.get("arguments") or {}).get("url")
            if isinstance(step.get("arguments"), dict) else None)
        if reason:
            return reason
    if action in ("type", "type_element", "build_sheet", "key",
                  "set_value") \
            and step.get("context") == "terminal":
        reason = shell_denial_reason(step.get("text"))
        if reason:
            return f"refusing dangerous shell text: {reason}"
    if action in ("shell", "run_command", "exec"):
        reason = shell_denial_reason(
            step.get("command") or step.get("text"))
        if reason:
            return f"refusing dangerous shell text: {reason}"
    return None


def verdict_step(step):
    """'deny', 'confirm' or 'allow' for a plan step.

    The layered verdict the command language and risk scoring build on.
    classify_step stays the two-way form older callers expect; a deny
    reads as 'destructive' there, and ConfirmationGate refuses it before
    any policy is consulted, so the deny cannot be approved away."""
    if step_denial_reason(step) is not None:
        return "deny"
    return "confirm" if classify_step(step) == "destructive" else "allow"


def classify_step(step):
    """Return 'destructive' or 'safe' for a plan step.

    'destructive' means the step must reach a human confirmation
    before it runs.  Launch steps are destructive by this measure:
    launching a program runs a command on the user's machine, so it
    is always significant (BugHunter C3, vibe S1)."""
    if not isinstance(step, dict):
        # Fail closed: an unclassifiable step shape confirms
        # rather than crashing the classifier (DD-A4).
        return "destructive"
    action = step.get("action")
    if step_denial_reason(step) is not None:
        # Hard deny (password manager, secure field, dangerous shell
        # text).  Two-way callers see 'destructive'; the gate refuses
        # it before any policy runs, so it can never be approved.
        return "destructive"
    if action in ("launch", "open", "open_app", "drag", "copy_region",
                  "read_clipboard", "hold_key", "hold_button",
                  "shell", "run_command", "exec", "build_sheet",
                  "set_value", "toggle", "browser_click",
                  "browser_type", "browser_snapshot", "observe",
                  "screenshot", "stream", "type_into_element"):
        # Launching runs a command; a drag can move or bin a file;
        # copying a screen region writes the clipboard; reading the
        # clipboard can surface a copied password; a held key or
        # button keeps acting until released.  All confirm.
        return "destructive"
    if action in ("type", "type_element") \
            and isinstance(step.get("text"), str) \
            and "\n" in step["text"].strip("\n"):
        # Multiline typing presses Return between lines, which can
        # submit a form or run a command halfway through.
        return "destructive"
    if action in ("mcp_tool", "browser_goto"):
        # An MCP tool call can change things outside this machine
        # and a browser navigation leaves the desktop; neither can
        # prove itself safe from its name alone. The MCP layer may
        # still let a provably read-only tool through its own gate,
        # but the plan step itself always confirms first.
        return "destructive"
    if action in ("type", "type_element", "key", "build_sheet",
                  "set_value") \
            and step.get("context") == "terminal":
        # The step's input lands in a terminal (the agent supplies
        # the context from where focus actually is): typed text is
        # a shell command, Return executes it, and build_sheet
        # types and confirms cell by cell.  All of it confirms.
        return "destructive"
    key_value = step.get("key") or step.get("combo")
    if action == "key" and not isinstance(key_value, str):
        return "destructive"
    if action == "key" and isinstance(key_value, str):
        combo = "+".join(p.strip()
                         for p in key_value.lower().split("+"))
        if combo in COMMAND_SURFACE_KEYS:
            return "destructive"
        combo_lower = key_value.lower()
        if combo_lower in ("delete", "shift+delete", "backspace",
                           "return", "enter", "kp_enter"):
            # Delete/Backspace removes the selection in any app,
            # and Return submits, sends or runs whatever has
            # focus. Both confirm in every context.
            return "destructive"
        if any(part in combo_lower for part in
               ("delete", "backspace")):
            return "destructive"
    if action in ("click_at", "right_click_at", "middle_click_at",
                  "multi_click_at"):
        # A coordinate click carries no element name at all, so
        # there is nothing to prove it is not a Delete/Send/Pay
        # button.  Treat it as destructive (confirmation required).
        return "destructive"
    if action in ("click", "double_click", "right_click",
                  "middle_click", "multi_click", "click_element",
                  "press_element"):
        target = step.get("target") or {}
        if not isinstance(target, dict):
            target = {}
        # Only string name fields can prove anything about the
        # target; a typed value (123, a list) proves nothing, so
        # the click stays unproven and therefore destructive
        # (DD-A4 - fail closed, exactly as for an unnamed click).
        name = ""
        for field in ("name_contains", "exact_name",
                      "label_contains"):
            value = target.get(field)
            if isinstance(value, str) and value:
                name = value
                break
        name = name.lower()
        if any(hint in name for hint in DESTRUCTIVE_NAME_HINTS):
            return "destructive"
        if not name:
            # No resolvable name: an element-index click (the main
            # shape planners emit) or a role-only target.  The gate
            # check runs before the element is resolved, so an
            # unnamed click cannot be proven safe - it must confirm
            # like a destructive one.
            return "destructive"
    return "safe"


class KillSwitch:
    """Checked before every step.  Trips when the stop file appears or
    when trip() is called (the web UI's kill button does both)."""

    def __init__(self, stop_file=None):
        default = os.path.expanduser("~/.local/share/deskdora/STOP")
        candidate = stop_file or os.environ.get(
            "DESKDORA_STOP_FILE", default)
        # The override may only point inside a DeskDora state
        # directory or a temp directory (tests). An arbitrary path
        # would let trip/reset truncate or unlink a user file.
        allowed_roots = [os.path.expanduser("~/.local/share/deskdora"),
                         os.path.expanduser("~/.deskdora"),
                         tempfile.gettempdir(),
                         os.environ.get("TMPDIR") or tempfile.gettempdir(),
                         os.environ.get("DESKDORA_DATA_DIR") or ""]
        real = os.path.normcase(
            os.path.realpath(os.path.expanduser(str(candidate))))
        if not any(root and (real == os.path.normcase(
                os.path.realpath(root)) or real.startswith(
                os.path.normcase(os.path.realpath(root)) + os.sep))
                for root in allowed_roots):
            candidate = default
        self.stop_file = candidate
        self._tripped = threading.Event()

    def trip(self):
        self._tripped.set()
        try:
            os.makedirs(os.path.dirname(self.stop_file), exist_ok=True)
            with open(self.stop_file, "w") as fh:
                fh.write("stop\n")
        except OSError as _exc:
            log.warning('suppressed error in safety: %s',_exc)

    def reset(self):
        # Explicit resume only. Clear the in-process event only
        # when the stop file is actually gone, so state reporting
        # never claims resumed while is_tripped() still trips.
        try:
            os.unlink(self.stop_file)
        except FileNotFoundError:
            pass
        except OSError as _exc:
            log.warning('kill switch resume failed: %s', _exc)
            return False
        self._tripped.clear()
        return True

    def is_tripped(self):
        return self._tripped.is_set() or os.path.exists(self.stop_file)


class PauseGate:
    """Cooperative pause, checked by the agent between steps.

    Pausing never freezes a half-executed action: the current step
    finishes, then the run waits at the boundary.  A kill that lands
    while paused still aborts the run - wait() returns False and the
    agent treats it exactly like a kill at any other boundary."""

    def __init__(self):
        self._paused = threading.Event()

    def request(self):
        self._paused.set()

    def clear(self):
        self._paused.clear()

    @property
    def paused(self):
        return self._paused.is_set()

    def wait(self, kill_switch, poll=0.15):
        """Block while paused.  False = the kill switch tripped
        during the wait (the run must stop, not resume)."""
        while self._paused.is_set():
            if kill_switch.is_tripped():
                return False
            time.sleep(poll)
        return not kill_switch.is_tripped()


class ConfirmationGate:
    """Wraps a policy callable: policy(step, description) -> bool.

    Every request and decision is recorded in self.history so the audit
    log (and the tests) can prove the gate was exercised.
    """

    def __init__(self, policy):
        self.policy = policy
        self.history = []

    def check(self, step, description="", requires_confirmation=None):
        """Ask the human policy if this step needs confirmation.

        `requires_confirmation` is the autonomy layer's verdict when
        the caller has one: True means autonomy.evaluate() already
        ordered this step confirmed, and the gate MUST honour that
        and consult the policy - it never re-classifies the step and
        overrules the stricter first decision (vibe S1).  When the
        caller has no autonomy verdict (None), the gate falls back
        to the single shared classifier, classify_step.

        A hard-denied step (password manager, secure field, dangerous
        shell text) is refused before either of those: the policy is
        not consulted, an autonomy 'allow' cannot wave it through, and
        no auto-approve can approve it.  Confirmation has no off
        switch, and a deny is not a confirmation question at all.
        History keeps a scrubbed copy, so typed text and credential
        values never land in a record."""
        denial = step_denial_reason(step)
        if denial is not None:
            self.history.append({
                "step": scrub_step_for_log(step),
                "description": scrub_for_log(description, _key="description"),
                "approved": False, "denied": denial,
            })
            return False
        # The gate classifies for itself. A caller saying safe
        # (autonomy miscategorisation, a stale verdict) cannot
        # wave a destructive step through.
        if classify_step(step) == "destructive":
            requires_confirmation = True
        elif requires_confirmation is None:
            requires_confirmation = False
        if not requires_confirmation:
            return True
        approved = bool(self.policy(step, description))
        self.history.append({
            "step": scrub_step_for_log(step),
            "description": scrub_for_log(description, _key="description"),
            "approved": approved,
        })
        return approved


def deny_all(step, description=""):
    return False


def terminal_policy(input_fn=input, out=print):
    def policy(step, description=""):
        shown = description or "one step of the task"
        out(f"\n[DeskDora] Confirmation needed: {shown}")
        try:
            answer = input_fn("Allow this action? [y/N] ")
        except EOFError:
            return False
        return answer.strip().lower() in ("y", "yes")
    return policy


class AllowList:
    """Applications the agent is permitted to launch.  Empty = allow all
    (the default for a personal, local tool); a non-empty list is enforced
    on every launch step."""

    def __init__(self, allowed=None):
        self.allowed = [a.lower() for a in (allowed or [])]

    def permits(self, command):
        # Non-string or empty commands never permit.
        if not isinstance(command, str) or not command.strip():
            return False
        # The deny list sits under the allow list: a password manager
        # or dangerous shell text is refused even when the allow list
        # is empty (allow all) or names the app explicitly.
        if _command_app_denial(command) is not None:
            return False
        if shell_denial_reason(command) is not None:
            return False
        if not self.allowed:
            return True
        parts = command.strip().split()
        if not parts:
            return False
        base = parts[0].strip("'\"").replace("\\", "/") \
            .split("/")[-1].lower()
        return base in self.allowed
