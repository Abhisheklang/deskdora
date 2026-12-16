## What this changes

<!-- One or two plain sentences. What was true before, what is true now. -->

## Why

<!-- The problem, with a link to the issue if there is one. -->

## How it was checked

- [ ] Tests added or updated, and the full suite passes locally
      (`python -m pytest tests -q`)
- [ ] For UI changes: screenshots at phone, tablet and desktop
      widths, inspected, with browser and server logs checked
- [ ] For behaviour changes: the failure was reproduced before
      the fix, not just reasoned about

## Safety checklist

- [ ] Confirmation before deleting, sending, paying or similar
      actions is unchanged, or stricter. There is no off switch.
- [ ] No password value is read, logged, stored or sent.
- [ ] No secret, token, personal email address or machine path
      is in the diff, the tests or the screenshots.
- [ ] New network calls name their recipient in the disclosure
      text (`src/deskdora/disclosure.py`) and the indicator.
- [ ] GitHub Actions stay pinned to full commit SHAs with a
      version comment, and workflow permissions stay minimal.
- [ ] User-facing copy has no em dashes and does not sell.

## Notes for the reviewer

<!-- Anything deliberately left out, and why. -->
