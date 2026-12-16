"""What leaves this computer, said plainly, before it leaves.

DeskDora can plan with a model on this machine or with a cloud
provider the user picked and pays for. Those are very different
privacy facts, so the app states them exactly:

* onboarding shows the disclosure text below and cannot be skipped
  past it - consent is recorded against a disclosure version and
  the recipient it was given for;
* the model picker and the persistent indicator name the recipient
  ("Sending to Anthropic Claude (api.anthropic.com)" versus
  "On this device: Ollama, nothing is sent");
* switching from an on-device planner to a remote one, or from one
  remote host to another, asks again. Changing only the model at
  the same host does not.

This module is the single source of that wording and those rules.
The server and the UI render what it returns; they do not invent
their own version. Nothing here touches the network or the disk:
callers pass the config dict in and persist what comes back.
"""

from __future__ import annotations

import ipaddress
from datetime import datetime, timezone
from urllib.parse import urlsplit

# Bump when the disclosure wording or the data categories change in
# a way a reasonable person would want to re-read. A stored consent
# for an older version no longer satisfies the gate.
DISCLOSURE_VERSION = 1

CONFIG_KEY = "disclosure_consent"

# Every category of data a planner request can carry. The onboarding
# screen lists these verbatim; keep the wording exact and complete.
DATA_CATEGORIES = (
    {
        "id": "task_text",
        "label": "Your task text",
        "detail": "The words you type or dictate for the task, "
        "including any names, numbers or text inside them.",
    },
    {
        "id": "screen_image",
        "label": "A picture of the screen",
        "detail": "A screenshot of the window or screen DeskDora is "
        "working on, sent so the model can see what you see. "
        "Anything visible in it is visible to the recipient.",
    },
    {
        "id": "accessibility_tree",
        "label": "On-screen labels and values",
        "detail": "The accessibility tree of the app in use: button "
        "and field labels, and the current value of ordinary text "
        "fields. Password fields are not listed at all; their "
        "values are never read and never sent.",
    },
    {
        "id": "ocr_text",
        "label": "Text read from the screen",
        "detail": "When a surface exposes no accessibility labels, "
        "text recognised from the screenshot by OCR.",
    },
    {
        "id": "memory_summary",
        "label": "A short memory summary",
        "detail": "A brief summary of past tasks and preferences "
        "DeskDora has stored, so the model does not start cold. "
        "You can view and clear it in Settings.",
    },
    {
        "id": "run_history",
        "label": "Steps already taken in this run",
        "detail": "The actions DeskDora has already taken or had "
        "refused during the current task, so the model can plan "
        "the next step.",
    },
    {
        "id": "voice_audio",
        "label": "Voice audio, only with cloud transcription",
        "detail": "If you choose a cloud speech-to-text provider, "
        "the audio you record is sent to that provider. Local "
        "transcription sends nothing.",
    },
)

# Stated on the same screen, so the boundary is not left to guesswork.
NEVER_SENT = (
    "Password values, from any field, in any mode.",
    (
        "Your provider API key as part of the prompt. It is sent only "
        "as the authentication header to the provider it belongs to."
    ),
    "Files or folders you did not ask DeskDora to work on.",
    (
        "Anything at all while DeskDora is idle. Requests happen only "
        "while a task, a question or a transcription is running."
    ),
)

# Hosts of the built-in provider presets, mirroring planners.py.
# Only the host is recorded here: it is the part the user is
# consenting to send data to.
KNOWN_PROVIDER_HOSTS = {
    "openai": "api.openai.com",
    "gemini": "generativelanguage.googleapis.com",
    "anthropic": "api.anthropic.com",
    "deepseek": "api.deepseek.com",
    "qwen": "dashscope.aliyuncs.com",
    "moonshot": "api.moonshot.ai",
    "mistral": "api.mistral.ai",
    "groq": "api.groq.com",
    "together": "api.together.xyz",
    "openrouter": "openrouter.ai",
    "xai": "api.x.ai",
    "cohere": "api.cohere.ai",
    "perplexity": "api.perplexity.ai",
    "fireworks": "api.fireworks.ai",
    "cerebras": "api.cerebras.ai",
    "sambanova": "api.sambanova.ai",
    "nvidia": "integrate.api.nvidia.com",
    "github": "models.github.ai",
    # Subscription plan providers send through the signed-in CLI.
    "codex-plan": "chatgpt.com",
    "claude-plan": "api.anthropic.com",
}

KNOWN_PROVIDER_LABELS = {
    "auto": "Auto (Ollama or built-in)",
    "builtin": "Built-in planner",
    "ollama": "Ollama",
    "lmstudio": "LM Studio",
    "openai": "OpenAI",
    "gemini": "Google Gemini",
    "anthropic": "Anthropic Claude",
    "deepseek": "DeepSeek",
    "qwen": "Qwen (Alibaba)",
    "moonshot": "Moonshot Kimi",
    "mistral": "Mistral AI",
    "groq": "Groq",
    "together": "Together AI",
    "openrouter": "OpenRouter",
    "xai": "xAI Grok",
    "cohere": "Cohere",
    "perplexity": "Perplexity",
    "fireworks": "Fireworks AI",
    "cerebras": "Cerebras",
    "sambanova": "SambaNova",
    "nvidia": "NVIDIA NIM",
    "github": "GitHub Models",
    "azure": "Azure OpenAI",
    "codex-plan": "ChatGPT plan (Codex CLI)",
    "claude-plan": "Claude plan (Claude Code CLI)",
}

_SUBSCRIPTION_INDICATORS = {
    "codex-plan": "Sending to OpenAI through your signed-in "
                  "Codex CLI. No API key is used.",
    "claude-plan": "Sending to Anthropic through your signed-in "
                   "Claude Code CLI. No API key is used.",
}

# Planners that run here unless the user pointed them elsewhere.
_LOCAL_PROVIDERS = ("auto", "builtin", "ollama", "lmstudio")


class ConsentRequired(Exception):
    """Raised when a planner would send data without consent."""

    def __init__(self, recipient):
        self.recipient = recipient
        super().__init__(
            "disclosure consent is required before sending data "
            f"to {recipient.get('label') or 'this provider'}"
        )


def _host_scope(host):
    """device | local-network | internet for one hostname."""
    host = (host or "").strip().lower().strip("[]")
    if not host:
        return "internet"
    if host in ("localhost",) or host.endswith(".localhost"):
        return "device"
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        if host.endswith(".local") or "." not in host:
            return "local-network"
        return "internet"
    if address.is_loopback:
        return "device"
    if address.is_private or address.is_link_local:
        return "local-network"
    return "internet"


def _parse_base_url(base_url):
    """(host, port) from a provider base URL, credentials dropped.

    A base URL can carry userinfo or a query string; neither is
    ever echoed back into the indicator or the consent record.
    """
    text = str(base_url or "").strip()
    if not text:
        return "", None
    if "://" not in text:
        text = "//" + text
    try:
        parts = urlsplit(text)
        return (parts.hostname or "").lower(), parts.port
    except ValueError:
        return "", None


def recipient_for(provider, base_url="", label="", model=""):
    """Describe who planner data goes to, for consent and display.

    ``provider`` is a preset id, a custom provider id, or "builtin".
    ``base_url`` is the effective endpoint when one is configured;
    it wins over the preset host, because a proxy or a self-hosted
    gateway is the real recipient. An unknown provider with no
    endpoint is treated as remote: fail closed, never assume local.
    """
    provider = str(provider or "").strip().lower() or "builtin"
    label = str(label or "").strip() or KNOWN_PROVIDER_LABELS.get(provider, provider)
    model = str(model or "").strip()
    host, port = _parse_base_url(base_url)
    if not host and provider in KNOWN_PROVIDER_HOSTS:
        host = KNOWN_PROVIDER_HOSTS[provider]
    if provider == "builtin" and not host:
        scope = "device"
    elif host:
        scope = _host_scope(host)
    elif provider in _LOCAL_PROVIDERS:
        scope = "device"
    else:
        scope = "internet"
    where = host + (f":{port}" if port else "")
    if provider in _SUBSCRIPTION_INDICATORS and not base_url:
        indicator = _SUBSCRIPTION_INDICATORS[provider]
    elif scope == "device":
        indicator = f"On this device: {label}. Nothing is sent."
        if where:
            indicator = f"On this device: {label} ({where}). Nothing is sent."
    elif scope == "local-network":
        indicator = f"Sending on your local network to {label}"
        indicator += f" ({where})." if where else "."
    else:
        indicator = f"Sending to {label}"
        indicator += f" ({where})." if where else "."
    return {
        "provider": provider,
        "label": label,
        "model": model,
        "host": host,
        "port": port,
        "scope": scope,
        "sends_off_device": scope != "device",
        "indicator": indicator,
        "aria_label": indicator,
    }


def recipient_line(recipient):
    """One line for a model picker card: who gets the data."""
    if recipient["scope"] == "device":
        return "Runs on this device. Your screen and task stay here."
    if recipient["scope"] == "local-network":
        where = recipient["host"] or "another machine"
        return (
            f"Sends your screen and task to {recipient['label']} "
            f"at {where} on your local network."
        )
    where = recipient["host"] or "the provider"
    return (
        f"Sends your screen and task to {recipient['label']} "
        f"({where}) over the internet."
    )


def indicator_state(recipient, active=False):
    """Payload for the persistent sending indicator.

    The indicator is shown whenever a planner is configured, not
    only mid-request, so the recipient is never a surprise. It is
    text, not colour alone, and carries a screen-reader label.
    """
    text = recipient["indicator"]
    if active and recipient["sends_off_device"]:
        text = text.replace("Sending", "Sending now", 1)
    return {
        "visible": True,
        "active": bool(active),
        "scope": recipient["scope"],
        "text": text,
        "aria_label": text,
        "tone": "local" if recipient["scope"] == "device" else "remote",
    }


def disclosure_text(recipient=None):
    """The exact onboarding disclosure, as plain text.

    The UI renders this wording; a test pins the load-bearing
    sentences so they cannot quietly soften.
    """
    lines = [
        "Before DeskDora starts: what is sent, and to whom",
        "",
    ]
    if recipient is not None:
        lines += [recipient_line(recipient), ""]
    lines.append("To plan a task, the model receives some or all of this:")
    lines.append("")
    for category in DATA_CATEGORIES:
        lines.append(f"- {category['label']}: {category['detail']}")
    lines += ["", "DeskDora never sends:"]
    lines.append("")
    for item in NEVER_SENT:
        lines.append(f"- {item}")
    lines += [
        "",
        (
            "DeskDora asks for your confirmation before actions such as "
            "deleting, sending or paying. That confirmation cannot be "
            "switched off."
        ),
        "",
        (
            "You can change the planner, or withdraw this consent, at "
            "any time in Settings. Withdrawing stops DeskDora from "
            "sending anything until you agree again. If you later "
            "switch to a different provider or a different server, "
            "DeskDora will show this screen again for the new recipient."
        ),
    ]
    return "\n".join(lines)


def consent_record(recipient, accepted_at=None):
    """The record to store in config when the user agrees."""
    when = accepted_at or datetime.now(timezone.utc)
    if isinstance(when, datetime):
        when = when.astimezone(timezone.utc).isoformat()
    return {
        "disclosure_version": DISCLOSURE_VERSION,
        "accepted": True,
        "accepted_at": str(when),
        "provider": recipient["provider"],
        "host": recipient["host"],
        "scope": recipient["scope"],
    }


def _stored_consent(config):
    record = (config or {}).get(CONFIG_KEY)
    return record if isinstance(record, dict) else {}


def consent_satisfied(config, recipient=None):
    """True when stored consent covers this recipient.

    A finished or skipped setup wizard is not consent: only an
    explicit record for the current disclosure version counts.
    Consent for an on-device planner does not cover a remote one,
    and consent for one remote host does not cover another. The
    same host with a different model is covered.
    """
    record = _stored_consent(config)
    if record.get("accepted") is not True:
        return False
    if record.get("disclosure_version") != DISCLOSURE_VERSION:
        return False
    if recipient is None:
        return True
    if recipient["scope"] == "device":
        return True
    if record.get("scope") == "device":
        return False
    return bool(recipient["host"]) and (record.get("host") == recipient["host"])


def onboarding_gate(config, recipient):
    """Whether onboarding may finish and the planner may run.

    There is no skip past this gate: without consent the result is
    ``allowed: False`` plus the exact text to show.
    """
    allowed = consent_satisfied(config, recipient)
    return {
        "allowed": allowed,
        "skippable": False,
        "disclosure_version": DISCLOSURE_VERSION,
        "disclosure_text": disclosure_text(recipient),
        "recipient": recipient,
        "indicator": indicator_state(recipient),
        "reason": ""
        if allowed
        else "Consent to the disclosure is required before "
        "DeskDora can use this planner.",
    }


def require_consent(config, recipient):
    """Raise ConsentRequired unless consent covers the recipient."""
    if not consent_satisfied(config, recipient):
        raise ConsentRequired(recipient)
    return True


def withdraw_consent(config):
    """Return a config copy with consent removed.

    The caller persists it. After withdrawal the gate closes again
    for every recipient, including on-device planners, until the
    disclosure is accepted once more.
    """
    updated = dict(config or {})
    updated.pop(CONFIG_KEY, None)
    return updated
