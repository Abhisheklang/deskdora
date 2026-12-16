# Contributing to DeskDora

DeskDora is a desktop agent for Linux, Windows and macOS. It
reads the accessibility tree, plans with a local or cloud model,
and acts only inside a mandatory confirmation layer. Small,
checked changes are welcome; the rules below are the ones a
reviewer will actually hold a change to.

## Setting up

You need Python 3.11 or newer.

```bash
git clone https://github.com/Abhisheklang/deskdora.git
cd deskdora
python -m venv .venv
. .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
python -m pytest tests -q
```

Platform extras exist for the drivers (`.[windows]`, `.[macos]`),
browser DOM grounding (`.[browser]`) and OCR (`.[vision]`). The
test suite runs headless: no desktop session is needed for most
of it, and the permission gate has an operator escape hatch the
suite uses (see `tests/conftest.py`).

## Rules that do not bend

- **Confirmation has no off switch.** Deleting, sending, paying
  and similar actions ask first, and a timeout means no. A
  change that adds a way around that will not be merged.
- **Password values are never read.** Password fields are listed
  by label only, in every mode, on every platform. The same goes
  for provider API keys: they travel as an authentication header
  to their own provider and appear nowhere else, including logs
  and error messages.
- **The phone companion controls the desktop.** DeskDora does not
  control phones. That direction is settled.
- **Disclosure names the recipient.** Any new network call states
  who receives what, in `src/deskdora/disclosure.py`, and the
  persistent indicator shows it. Consent is recorded against a
  disclosure version; skipping onboarding is not consent.
- **No secret or personal detail in the tree.** No tokens, no
  personal email addresses, no machine-specific paths, in code,
  tests, docs or screenshots. CI scans for these. Commit with an
  email address you are happy to publish.
- **Actions stay pinned.** Every GitHub Action is pinned to a
  full commit SHA with a version comment, workflows declare
  minimal `permissions:`, and every job has a timeout.
  Dependabot proposes the updates.

## Code and copy style

- Write like a person: plain names, sparse comments that explain
  why, no boilerplate. User-facing copy has no em dashes (use a
  hyphen, a comma or a full stop) and does not sell. State what
  a thing does.
- Dropdowns, date and time pickers and suggestion lists are
  custom-built in the app's own design. Never use the operating
  system or browser built-in pickers.
- New modules under active hardening (currently
  `disclosure.py` and `updater.py`) pass the full ruff rule set,
  `ruff format --check` and mypy. The whole tree passes the
  critical lint rules (syntax, undefined names). Widening the
  strict lists is welcome; shrinking them is not.
- Prove a bug before fixing it: a failing test or a reproduced
  run first, the fix at the source, then the same test passing.

## Tests

- Add tests with the change, in the matching `tests/test_*.py`
  file or a new one named for the feature.
- UI changes need screenshots inspected at phone, tablet and
  desktop widths, plus a look at the browser and server logs for
  each screen. A change to a shared element (footer, navigation,
  a global label) means recapturing that project's screenshots
  and recording so they show the current app.
- The coverage floor in CI only moves up.

## Pull requests

Use the template. Say what was true before, what is true now,
and how it was checked. One topic per pull request; a drive-by
refactor inside a bug fix makes both harder to review.

Releases are built by CI into a draft and published by the
maintainer by hand. See `docs/release-process.md`.

Security problems go through the private route in
[SECURITY.md](SECURITY.md), never a public issue or pull request.
