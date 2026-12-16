# Disclosure, consent and the recipient indicator

DeskDora plans with a model on this machine or with a cloud
provider the user picked. Those are different privacy facts, and
the app states them exactly, before anything is sent.

The single source of the wording and the rules is
`src/deskdora/disclosure.py`. The server and the UI render what
it returns. They do not write their own version.

## The onboarding gate

First-run setup shows the disclosure screen: what the model
receives, what DeskDora never sends, and who the recipient is for
the planner the user picked. The screen cannot be skipped past.
Finishing or skipping the rest of setup is not consent; only an
explicit agreement, recorded in config, opens the gate.

The record stored under `disclosure_consent` in `config.json`:

```json
{
  "disclosure_version": 1,
  "accepted": true,
  "accepted_at": "2026-12-16T16:00:00+00:00",
  "provider": "anthropic",
  "host": "api.anthropic.com",
  "scope": "internet"
}
```

Rules the gate enforces (`consent_satisfied`):

- A consent for an older disclosure version no longer counts.
  When the wording or the data categories change in a way a
  reasonable person would want to re-read, `DISCLOSURE_VERSION`
  goes up and everyone sees the screen again.
- Consent for an on-device planner does not cover a remote one.
- Consent for one remote host does not cover another. Switching
  provider, or pointing a provider at a different base URL (a
  proxy, a gateway, a self-hosted server), asks again.
- Changing only the model at the same host does not ask again.
- Withdrawing consent in Settings closes the gate for every
  planner until the disclosure is accepted once more.

## What is sent

`DATA_CATEGORIES` in `disclosure.py` is the exact list shown to
the user: task text, a picture of the screen, on-screen labels
and values, OCR text when there are no labels, a short memory
summary, the steps already taken in the run, and voice audio
only when a cloud transcription provider was chosen.

`NEVER_SENT` is shown on the same screen: password values (from
any field, in any mode), the provider API key as part of the
prompt (it travels only as the authentication header to its own
provider), files the user did not ask DeskDora to work on, and
anything at all while DeskDora is idle.

## The recipient indicator

Wherever a planner is configured, the UI shows who receives the
data, in words, not colour alone:

- `On this device: Ollama (127.0.0.1:11434). Nothing is sent.`
- `Sending on your local network to LM Studio (192.168.1.20:1234).`
- `Sending to Anthropic Claude (api.anthropic.com).`

The indicator is persistent, not only shown mid-request, and it
carries the same text as its screen-reader label. While a request
is in flight the remote form reads "Sending now to ...". Model
picker cards carry the one-line form from `recipient_line`, so
the choice is informed before it is made.

Recipient resolution (`recipient_for`) treats the effective base
URL as the truth: a preset pointed at a proxy names the proxy.
Loopback is on-device, private and link-local addresses and
`.local` names are the local network, everything else is the
internet. An unknown provider with no endpoint is treated as
remote. Failing closed is deliberate: DeskDora never claims data
stays here unless it can see that it does. Credentials embedded
in a base URL are never echoed into the indicator or the consent
record.

Subscription planners that run through a signed-in command-line
tool name that service as the recipient the same way, with the
label passed in by the caller.

## Wiring contract for the server and UI

- Onboarding: call `onboarding_gate(config, recipient)`. While
  `allowed` is false, show `disclosure_text` and do not finish
  setup. On agreement, persist `consent_record(recipient)` under
  `disclosure_consent`.
- Before any planner request: `require_consent(config, recipient)`
  raises `ConsentRequired` when the gate is closed. Refuse the
  run with the disclosure screen, not a generic error.
- Status and settings payloads: include `indicator_state(...)`
  so every surface shows the same recipient text.
- Settings: a withdraw control that persists
  `withdraw_consent(config)`, and the disclosure text readable at
  any time, not only during onboarding.
