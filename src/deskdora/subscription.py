"""Subscription plan providers: plan with the user's own signed-in
Codex or Claude Code CLI instead of an API key.

DeskDora never reads the CLI's credential files, never sees a token
and never asks for a password.  It runs the CLI the user already
signed into, in a mode where the CLI can only answer with text:

* the binary is resolved once and checked before it is trusted
  (absolute path, owned by the user or root, not writable by group
  or others, not sitting inside the current working directory);
* the child process gets a trimmed environment built from an
  allow-list, so no API key or token variable from DeskDora's own
  environment can leak into the CLI (that also stops a stray
  OPENAI_API_KEY / ANTHROPIC_API_KEY from silently switching the
  CLI from the subscription to metered API billing);
* tools are switched off at the CLI level (shell, apps, browser,
  computer use, plugins, hooks, MCP, web search) and the run
  happens in a fresh empty directory with a read-only sandbox and
  no persisted session;
* the reply is verified after the fact: if the event stream shows
  any tool call, command run, file change or web search, the whole
  reply is discarded and the plan fails closed.  A CLI version that
  ignores a disable flag therefore cannot act behind our back;
* sign-in is detected by asking the CLI itself (`codex login
  status`, `claude auth status`).  Anything that is not a clear
  yes counts as signed out, and planning refuses with instructions
  to sign in through the CLI directly.

The planner classes match the shape of the cloud planners in
planners.py (plan / complete_text / available / test_connection),
so the agent loop does not care which kind it is holding.  The
returned plan still passes the same validate_plan allow-list and
the same confirmation gate as every other planner.  Nothing here
weakens that.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile

from .planners import (SYSTEM_PROMPT, PlanError, _extract_json_plan,
                       _user_prompt, validate_plan)


class SubscriptionError(PlanError):
    """The subscription CLI cannot be used as configured.  A
    PlanError subclass so existing planner error handling applies."""


# Environment variables the CLI is allowed to inherit.  Everything
# else is dropped, which is the point: keys, tokens and cloud
# credentials present in DeskDora's environment never reach the CLI.
# CODEX_HOME / CLAUDE_CONFIG_DIR only point at the CLI's own config
# directory; DeskDora does not open anything inside them.
_ENV_ALLOW = (
    "PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "LC_CTYPE",
    "TERM", "TMPDIR", "TZ",
    "CODEX_HOME", "CLAUDE_CONFIG_DIR",
    # Windows needs these for any process to start sensibly.
    "SystemRoot", "windir", "ComSpec", "PATHEXT", "APPDATA",
    "LOCALAPPDATA", "USERPROFILE", "ProgramFiles", "ProgramData",
    "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE",
)

# Belt and braces on top of the allow-list: if a future edit widens
# the allow-list, these names still never pass.
_ENV_NEVER = ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "CODEX_ACCESS_TOKEN",
              "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_AUTH_TOKEN")


def trimmed_env(source=None):
    """Build the child environment from the allow-list only."""
    source = os.environ if source is None else source
    env = {}
    for name in _ENV_ALLOW:
        if name in _ENV_NEVER:
            continue
        value = source.get(name)
        if value:
            env[name] = value
    # A CLI that decides it is interactive could hang waiting on a
    # terminal that is not there.  Say so plainly.
    env["TERM"] = "dumb"
    env["NO_COLOR"] = "1"
    env["CI"] = "1"
    return env


def check_trusted_binary(path, cwd=None):
    """Return the canonical path if `path` is a binary DeskDora may
    run, else raise SubscriptionError saying why not.

    The checks are the ones that matter for a binary we hand a
    prompt to: it must be a real executable file at an absolute
    path, owned by this user or root, not writable by anyone else,
    and not planted inside the directory DeskDora happens to be
    running from (a downloaded project folder must not be able to
    shadow `codex` or `claude`).  POSIX ownership/mode checks are
    skipped on Windows, where the ACL model is different; the
    absolute-path and not-in-cwd checks still apply there.
    """
    if not path or not os.path.isabs(path):
        raise SubscriptionError(
            f"subscription CLI path must be absolute, got {path!r}")
    real = os.path.realpath(path)
    if not os.path.isfile(real):
        raise SubscriptionError(f"subscription CLI not found: {path}")
    if not os.access(real, os.X_OK):
        raise SubscriptionError(f"subscription CLI is not executable: {path}")
    # normcase folds case on Windows, where the same directory can
    # be spelled with different casing by cwd, HOME/USERPROFILE and
    # the binary path; on POSIX it is a no-op.
    here = os.path.normcase(os.path.realpath(cwd or os.getcwd()))
    home = os.path.normcase(os.path.realpath(os.path.expanduser("~")))
    real_cmp = os.path.normcase(real)
    # A binary sitting in the working directory, or anywhere under
    # a project folder DeskDora was launched from, could have been
    # planted by that project.  The home directory itself is the
    # exception: ~/.local/bin is a normal install location, so only
    # a binary directly in ~ is refused from there.
    planted = os.path.dirname(real_cmp) == here or (
        real_cmp.startswith(here + os.sep) and here != home)
    if planted:
        raise SubscriptionError(
            "refusing to run a subscription CLI from inside the "
            f"current directory ({here}); install it normally or "
            "point DeskDora at the installed copy")
    if os.name == "posix":
        st = os.stat(real)
        if st.st_uid not in (0, os.geteuid()):
            raise SubscriptionError(
                f"subscription CLI {real} is owned by another user "
                f"(uid {st.st_uid}); refusing to run it")
        if st.st_mode & 0o022:
            raise SubscriptionError(
                f"subscription CLI {real} is writable by group or "
                "others; refusing to run it until its permissions "
                "are tightened")
    return real


def resolve_binary(name, explicit=None, which=shutil.which):
    """Find and vet the CLI binary.  An explicit user-configured
    path wins; otherwise PATH lookup, then the same vetting."""
    candidate = explicit or which(name)
    if not candidate:
        raise SubscriptionError(
            f"{name} CLI is not installed or not on PATH. Install it, "
            f"sign in with it once, then pick this provider again.")
    return check_trusted_binary(candidate)


# ---------------------------------------------------------------------------
# Per-CLI command lines
# ---------------------------------------------------------------------------

# Codex features that must be off for a text-only planner.  Verified
# against `codex features list` / `codex exec --help` on the build
# machine; an older CLI that does not know one of these names exits
# with an error, which we surface instead of guessing.
_CODEX_DISABLE = ("shell_tool", "apps", "browser_use", "computer_use",
                  "plugins", "hooks", "multi_agent", "image_generation",
                  "view_image", "tool_suggest")


def codex_argv(binary, workdir, model=""):
    argv = [binary, "exec",
            "--sandbox", "read-only",
            "--ephemeral",
            "--skip-git-repo-check",
            "--ignore-user-config",   # no MCP servers, plugins or hooks
            "--ignore-rules",
            "--color", "never",
            "--json",
            "-C", workdir,
            "-c", 'approval_policy="never"',
            "-c", 'web_search="disabled"']
    for feature in _CODEX_DISABLE:
        argv += ["--disable", feature]
    if model:
        argv += ["-m", model]
    argv.append("-")  # prompt on stdin, never in argv / process list
    return argv


def claude_argv(binary, model="", system_prompt=""):
    # --tools "" removes the built-in tools, --strict-mcp-config with
    # an empty server map removes MCP, --setting-sources "" loads no
    # user/project settings (so no hooks), and the session is not
    # persisted.  Flag spellings are from the Claude Code CLI docs;
    # they are not verified against a live binary on this machine,
    # and a CLI that rejects one fails closed with its own message.
    argv = [binary, "-p",
            "--output-format", "json",
            "--tools", "",
            "--strict-mcp-config",
            "--mcp-config", '{"mcpServers": {}}',
            "--setting-sources", "",
            "--disable-slash-commands",
            "--no-session-persistence"]
    if model:
        argv += ["--model", model]
    if system_prompt:
        argv += ["--system-prompt", system_prompt]
    return argv


_SIGN_IN = {
    "codex-plan": {
        "binary": "codex",
        "label": "ChatGPT plan (Codex CLI)",
        "status_argv": lambda b: [b, "login", "status"],
        "sign_in_hint": "run `codex login` in a terminal",
    },
    "claude-plan": {
        "binary": "claude",
        "label": "Claude plan (Claude Code CLI)",
        "status_argv": lambda b: [b, "auth", "status"],
        "sign_in_hint": "run `claude auth login` in a terminal",
    },
}

PROVIDER_IDS = tuple(_SIGN_IN)


def _looks_signed_in(stdout, returncode):
    """A clear yes or nothing.  Exit 0 alone is not enough, and
    neither is output we do not recognise."""
    if returncode != 0:
        return False
    text = (stdout or "").strip()
    if not text:
        return False
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        data = None
    if isinstance(data, dict):
        for key in ("loggedIn", "logged_in", "authenticated", "signedIn"):
            if key in data:
                return data[key] is True
        return False
    lowered = text.lower()
    if "not logged in" in lowered or "logged out" in lowered:
        return False
    return "logged in" in lowered


def _default_runner(argv, prompt, env, cwd, timeout):
    proc = subprocess.run(argv, input=prompt, capture_output=True,
                          text=True, timeout=timeout, env=env, cwd=cwd)
    return proc.returncode, proc.stdout, proc.stderr


class SubscriptionPlanner:
    """Planner backed by a signed-in Codex or Claude Code CLI.

    `runner(argv, prompt, env, cwd, timeout) -> (rc, stdout, stderr)`
    is injectable so tests can drive the whole class with a fake CLI
    and no account.  The default runner is a plain subprocess with
    the trimmed environment; the prompt travels on stdin.
    """

    cloud = True
    subscription = True

    def __init__(self, provider_id, binary_path="", model="",
                 timeout=180, memory=None, runner=None, which=None):
        if provider_id not in _SIGN_IN:
            raise SubscriptionError(
                f"unknown subscription provider: {provider_id!r} "
                f"(known: {', '.join(sorted(_SIGN_IN))})")
        spec = _SIGN_IN[provider_id]
        self.provider = provider_id
        self.name = provider_id
        self.label = spec["label"]
        self._spec = spec
        self._binary_name = spec["binary"]
        self._explicit_binary = binary_path or ""
        self._which = which or shutil.which
        self.model = model or ""
        self.timeout = timeout
        self.memory = memory
        self.extra_context = ""
        self._runner = runner or _default_runner
        self._binary = None
        self._signed_in = None

    # -- trust and sign-in -------------------------------------------------

    def binary(self):
        if self._binary is None:
            self._binary = resolve_binary(
                self._binary_name, self._explicit_binary or None,
                which=self._which)
        return self._binary

    def sign_in_status(self, refresh=False):
        """Ask the CLI whether the user is signed in.  Returns a
        dict for settings/onboarding cards; never raises, and never
        looks at credential files."""
        if self._signed_in is not None and not refresh:
            return dict(self._signed_in)
        status = {"provider": self.provider, "label": self.label,
                  "installed": False, "signed_in": False,
                  "binary": None, "detail": ""}
        try:
            binary = self.binary()
        except SubscriptionError as exc:
            status["detail"] = str(exc)
            self._signed_in = status
            return dict(status)
        status["installed"] = True
        status["binary"] = binary
        try:
            rc, out, err = self._runner(
                self._spec["status_argv"](binary), "", trimmed_env(),
                tempfile.gettempdir(), 30)
        except Exception as exc:  # timeout, exec failure, fake runner
            status["detail"] = f"could not ask {self._binary_name} " \
                               f"about sign-in: {exc}"
            self._signed_in = status
            return dict(status)
        status["signed_in"] = _looks_signed_in(out, rc)
        if not status["signed_in"]:
            status["detail"] = (
                f"not signed in - {self._spec['sign_in_hint']}, then "
                "try again. DeskDora never asks for your password.")
        self._signed_in = status
        return dict(status)

    def available(self):
        status = self.sign_in_status()
        return bool(status["installed"] and status["signed_in"])

    def _require_ready(self):
        status = self.sign_in_status()
        if not status["installed"]:
            raise SubscriptionError(status["detail"])
        if not status["signed_in"]:
            raise SubscriptionError(
                f"{self.label} is not signed in. "
                f"{self._spec['sign_in_hint'].capitalize()} first - "
                "DeskDora uses that sign-in and never asks for your "
                "password or reads the CLI's credential files.")

    # -- completion --------------------------------------------------------

    def _complete(self, system, user, max_tokens=None):
        self._require_ready()
        binary = self.binary()
        prompt = user if self.provider == "claude-plan" else \
            system + "\n\n" + user
        with tempfile.TemporaryDirectory(prefix="deskdora-plan-") as workdir:
            if self.provider == "codex-plan":
                argv = codex_argv(binary, workdir, self.model)
            else:
                argv = claude_argv(binary, self.model,
                                   system_prompt=system)
            try:
                rc, out, err = self._runner(
                    argv, prompt, trimmed_env(), workdir, self.timeout)
            except subprocess.TimeoutExpired:
                raise SubscriptionError(
                    f"{self.label} did not answer within "
                    f"{self.timeout} seconds")
            except OSError as exc:
                raise SubscriptionError(
                    f"could not run {self._binary_name}: {exc}")
        if rc != 0:
            detail = _first_line(err) or _first_line(out)
            raise SubscriptionError(
                f"{self.label} failed (exit {rc})"
                + (f": {detail}" if detail else ""))
        if self.provider == "codex-plan":
            return _parse_codex_events(out, self.label)
        return _parse_claude_result(out, self.label)

    def plan(self, goal, observation, history=None):
        user = _user_prompt(goal, observation, self.memory, history,
                            getattr(self, "extra_context", ""))
        content = self._complete(SYSTEM_PROMPT, user)
        plan = _extract_json_plan(content)
        return validate_plan(plan, element_count=len(observation.elements))

    def complete_text(self, system, user):
        return self._complete(system, user)

    def test_connection(self):
        try:
            text = self._complete(
                "You are a connection test. Reply with exactly: OK",
                "ping")
        except PlanError as exc:
            return False, str(exc)
        return True, f"{self.label} answered: {text[:60]!r}"


def _first_line(text, limit=300):
    for line in (text or "").splitlines():
        line = line.strip()
        if line:
            return line[:limit]
    return ""


# Event/item types that mean the CLI did something other than think
# and answer.  Any of these in the stream discards the whole reply:
# tools were supposed to be off, so seeing one means this CLI
# version ignored a disable flag and cannot be trusted this run.
_CODEX_FORBIDDEN_ITEMS = {
    "command_execution", "file_change", "mcp_tool_call", "web_search",
    "tool_call", "function_call", "computer_use", "browser_use",
    "image_generation", "collab_tool_call",
}
_CODEX_ALLOWED_ITEMS = {"agent_message", "reasoning", "plan_update",
                        "todo_list", "error"}


def _parse_codex_events(stdout, label):
    """Extract the final agent message from `codex exec --json`
    JSONL, failing closed on any tool activity."""
    message = ""
    saw_event = False
    for line in (stdout or "").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except ValueError:
            raise SubscriptionError(
                f"{label} produced output DeskDora cannot verify; "
                "discarding it")
        if not isinstance(event, dict):
            raise SubscriptionError(
                f"{label} produced output DeskDora cannot verify; "
                "discarding it")
        saw_event = True
        etype = str(event.get("type") or "")
        if etype in ("error", "turn.failed"):
            detail = ""
            err = event.get("error") or event.get("message") or ""
            if isinstance(err, dict):
                detail = str(err.get("message") or "")
            elif err:
                detail = str(err)
            raise SubscriptionError(
                f"{label} reported an error"
                + (f": {detail[:300]}" if detail else ""))
        item = event.get("item")
        if isinstance(item, dict):
            itype = str(item.get("type") or "")
            if itype in _CODEX_FORBIDDEN_ITEMS or \
                    itype not in _CODEX_ALLOWED_ITEMS:
                raise SubscriptionError(
                    f"{label} tried to use a tool ({itype or 'unknown'}) "
                    "even though tools are disabled for planning; "
                    "the reply was discarded and nothing was run")
            if itype == "agent_message" and item.get("text"):
                message = str(item["text"])
    if not saw_event or not message.strip():
        raise SubscriptionError(f"{label} returned no answer")
    return message


def _parse_claude_result(stdout, label):
    """Extract the result text from `claude -p --output-format json`,
    failing closed on any sign of tool use."""
    text = (stdout or "").strip()
    try:
        data = json.loads(text)
    except ValueError:
        raise SubscriptionError(
            f"{label} produced output DeskDora cannot verify; "
            "discarding it")
    if isinstance(data, list):
        # Some versions print the message list; scan it the same way.
        blocks = []
        result = ""
        for entry in data:
            if not isinstance(entry, dict):
                continue
            if entry.get("type") == "result":
                result = str(entry.get("result") or "")
            msg = entry.get("message") or {}
            for block in msg.get("content") or []:
                if isinstance(block, dict):
                    blocks.append(block)
        if any(b.get("type") == "tool_use" for b in blocks):
            raise SubscriptionError(
                f"{label} tried to use a tool even though tools are "
                "disabled for planning; the reply was discarded and "
                "nothing was run")
        if result.strip():
            return result
        joined = "".join(str(b.get("text") or "") for b in blocks
                         if b.get("type") == "text")
        if joined.strip():
            return joined
        raise SubscriptionError(f"{label} returned no answer")
    if not isinstance(data, dict):
        raise SubscriptionError(
            f"{label} produced output DeskDora cannot verify; "
            "discarding it")
    if data.get("permission_denials"):
        raise SubscriptionError(
            f"{label} tried to use a tool even though tools are "
            "disabled for planning; the reply was discarded and "
            "nothing was run")
    if data.get("is_error") or data.get("subtype") not in (None, "success"):
        detail = str(data.get("result") or data.get("error") or "")[:300]
        raise SubscriptionError(
            f"{label} reported an error"
            + (f": {detail}" if detail else ""))
    result = data.get("result")
    if not isinstance(result, str) or not result.strip():
        raise SubscriptionError(f"{label} returned no answer")
    return result


def subscription_status(which=None):
    """Sign-in cards for onboarding/settings: one entry per plan
    provider, safe to call when neither CLI is installed."""
    out = []
    for provider_id in PROVIDER_IDS:
        planner = SubscriptionPlanner(provider_id, which=which)
        out.append(planner.sign_in_status())
    return out


def make_subscription_planner(provider_id, settings=None, memory=None,
                              runner=None, which=None):
    settings = settings or {}
    return SubscriptionPlanner(
        provider_id,
        binary_path=str(settings.get("binary_path") or ""),
        model=str(settings.get("model") or ""),
        memory=memory, runner=runner, which=which)


# Keep a name for callers that think in planner-registry terms.
def is_subscription_provider(provider_id):
    return provider_id in _SIGN_IN
