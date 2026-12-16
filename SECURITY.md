# Security policy

DeskDora operates a real desktop: it reads the screen, types,
clicks and runs tasks on the user's behalf. A security flaw here
is not an abstract bug, so reports are taken seriously and fixed
at the source.

## Reporting a vulnerability

Report privately through GitHub: open the repository's
**Security** tab and choose **Report a vulnerability**
(private vulnerability reporting). Please do not open a public
issue for a security problem, and do not post exploit details
publicly before a fix is out.

A useful report says:

- the DeskDora version and platform (Linux X11 or Wayland,
  Windows, macOS Intel or Apple silicon);
- the planner in use (built-in, local model, or cloud provider),
  without any API key;
- the smallest sequence of steps that shows the problem;
- what an attacker gains: what they can read, send, click or run,
  and what access they need first.

You should get an acknowledgement within a week. Fixes ship in a
normal release with the issue described in plain language; there
is no separate security-only channel.

## Supported versions

Only the latest release is supported. DeskDora is a single
maintainer project with no long-term support branches, so please
reproduce against the latest release before reporting.

## What counts as a vulnerability

Examples that are in scope:

- Bypassing, weakening or timing out the mandatory confirmation
  before deleting, sending, paying or similar actions. That
  confirmation has no off switch by design; any way around it is
  a vulnerability.
- Reading, logging, storing or sending a password value, or
  sending screen content to a recipient the disclosure screen did
  not name.
- The phone companion, the local API or the MCP server accepting
  commands from someone who has not paired or authenticated.
- The updater installing a package whose checksum does not match
  the release checksum file, installing without an explicit user
  action, or a rollback that restores something other than the
  kept previous version.
- A crafted task, web page, document or model reply making
  DeskDora act outside the app or folder the user pointed it at.
- Secrets (provider API keys, pairing PINs, webhook secrets)
  appearing in logs, run history, backups or error messages.

Out of scope:

- Actions DeskDora took after the user confirmed them. The
  confirmation text is the contract; if it was unclear, that is
  still worth reporting as a bug.
- A cloud provider mishandling data the user consented to send
  it. Report that to the provider; tell us too if the disclosure
  wording misled you about what was sent.
- Unsigned-build warnings on Windows and macOS. There is no
  Apple or Windows signing licence behind DeskDora yet, so
  SmartScreen and Gatekeeper warn on first open. That is
  expected, and it is why every release carries a SHA256SUMS
  file and a build provenance attestation: verify the download
  instead of trusting the warning away.
- Denial of service against your own machine by a task you ran.

## Verifying a release

Every release asset is listed in `SHA256SUMS`, and every asset
carries a GitHub build provenance attestation tying it to the
workflow run that built it.

- Linux: `sha256sum --check SHA256SUMS`
- macOS: `shasum -a 256 -c SHA256SUMS`
- Windows: compare `Get-FileHash <file>` with `SHA256SUMS`
- Provenance: `gh attestation verify <file> --repo Abhisheklang/deskdora`

`deskdora.spdx.json` in each release is the software bill of
materials: the components and versions that went into the build.

## Safe harbour

Good-faith research on your own machine and your own accounts is
welcome. Do not test against other people's computers, accounts
or data, do not keep or share data you reached by accident, and
give the fix a reasonable window before publishing details.
