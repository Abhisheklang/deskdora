# Release process

CI builds a release. A person publishes it. That split is
deliberate and does not change for a hotfix.

## What CI does

The Release builds workflow (`.github/workflows/release.yml`) is
manual: dispatch it with the tag, for example `v3.9.0`. It then:

1. Builds the four platform packages in parallel, read-only
   token, pinned actions, a timeout on every job:
   Linux `.deb`, Windows zip, macOS Apple silicon zip and DMG,
   macOS Intel zip and DMG (built for macOS 12 Monterey and
   later). Build tools are pinned to exact versions.
2. Generates `deskdora.spdx.json`, an SPDX 2.3 software bill of
   materials, from the declared dependencies and the versions
   actually installed for the build
   (`.github/scripts/make_sbom.py`).
3. Writes `SHA256SUMS` over every asset and verifies it in the
   same job, so a corrupt upload fails the run.
4. Attests build provenance for every asset
   (`actions/attest-build-provenance`), tying each file to this
   repository, workflow and commit.
5. Creates or updates the release as a **draft** and uploads the
   assets. CI never publishes: the create call carries `--draft`
   and there is no publish step anywhere in the workflow.

The Windows and macOS builds are unsigned. There is no signing
identity, and the workflow does not pretend otherwise: no
signing or notarization step exists to silently skip. The DMG
script (`.github/scripts/make-dmg.sh`) states the unsigned fact
inside the image, with the Gatekeeper steps.

## What the maintainer does

1. Check the draft: asset list complete (four builds, DMGs,
   `SHA256SUMS`, `deskdora.spdx.json`), notes accurate for this
   version, screenshots and recording current. A change to a
   shared UI element means recapturing them before publishing.
2. Download one asset and verify it the way a user would:
   checksum against `SHA256SUMS`, and
   `gh attestation verify <file> --repo Abhisheklang/deskdora`.
3. Publish the draft by hand.

## Repository hardening behind this

- Every action pinned to a full commit SHA with a version
  comment; Dependabot proposes grouped updates with a seven-day
  cooldown for routine bumps.
- Workflows default to a read-only token. Only the release
  publish job and the scanning jobs hold extra permissions, each
  named on the job. Every job has a timeout.
- CI gates: tests on Linux, Windows and macOS; a coverage floor
  that only moves up; lint, format and type checks; repository
  hygiene (pins, permissions, secret and machine-path leaks);
  workflow policy scanning; full-history secret scanning;
  dependency review on pull requests and a dependency audit;
  CodeQL and OpenSSF Scorecard on a schedule. Scorecard results
  stay in the repository's code scanning tab; publishing them to
  the public Scorecard API is a separate maintainer decision.
- `SECURITY.md` is the reporting route. `CONTRIBUTING.md` states
  the rules a reviewer holds changes to.
