# Install, update, roll back

DeskDora ships four builds per release: a Linux `.deb`, a Windows
zip, and macOS builds for Apple silicon and Intel (zip and DMG
each). The Windows and macOS builds are unsigned: there is no
Apple or Windows signing licence behind DeskDora yet, so both
systems warn on first open. That warning is expected. Integrity
comes from the release checksum file and the build provenance
attestation, so verify the download instead of trusting the
warning away.

## Verify any download

Every release carries `SHA256SUMS` covering every asset, and a
`deskdora.spdx.json` software bill of materials.

- Linux: `sha256sum --check SHA256SUMS`
- macOS: `shasum -a 256 -c SHA256SUMS`
- Windows (PowerShell): `Get-FileHash .\deskdora-windows-x64.zip`
  and compare with the line in `SHA256SUMS`.
- Provenance, any platform with the GitHub CLI:
  `gh attestation verify <file> --repo Abhisheklang/deskdora`

A mismatch means stop: delete the file and download it again.

## Linux

1. Download the `.deb` and `SHA256SUMS`, verify as above.
2. Install: `sudo apt install ./deskdora_<version>_amd64.deb`
3. Start DeskDora from the app grid, or run `deskdora`.

From source instead:

```bash
git clone https://github.com/Abhisheklang/deskdora.git
cd deskdora
pip install -e .
deskdora
```

## Windows

1. Download `deskdora-windows-x64.zip` and `SHA256SUMS`, verify.
2. Extract `deskdora.exe` somewhere you keep programs.
3. Double-click it. SmartScreen says Windows protected your PC
   because the file is unsigned. Click **More info**, then
   **Run anyway**.

## macOS

Apple silicon: `deskdora-macos-arm64.dmg`. Intel (macOS 12
Monterey and later): `deskdora-macos-intel-x64.dmg`. A zip of the
bare executable is published alongside each DMG.

1. Download the DMG for your Mac and `SHA256SUMS`, verify.
2. Open the DMG and drag DeskDora.app to Applications. The image
   also carries a READ-ME-FIRST with these steps.
3. Right-click (or Control-click) DeskDora.app and choose
   **Open**, then confirm **Open**. Do not double-click the
   first time; Gatekeeper blocks unsigned apps opened that way.
4. If macOS still refuses, remove the download quarantine flag:
   `xattr -dr com.apple.quarantine /Applications/DeskDora.app`
5. DeskDora needs Accessibility permission to read and control
   other apps: System Settings, Privacy and Security,
   Accessibility, enable DeskDora.

The DMG is built by `.github/scripts/make-dmg.sh`. It signs and
notarizes nothing, and says so in the image. Anyone with a Mac
can rebuild one from a built binary:

```bash
bash .github/scripts/make-dmg.sh dist/deskdora DeskDora.dmg 3.9.0
```

## Updating

DeskDora never updates itself silently, and never downloads in
the background. The pieces, in `src/deskdora/updater.py`:

- **Check.** `deskdora update-check`, or the opt-in daily check
  (off until turned on in onboarding or Settings). A check is
  one request to `api.github.com` asking for the latest release;
  it downloads nothing. The disclosure screen covers it.
- **Download and verify.** The package you pick is downloaded
  and its SHA-256 checked against the release `SHA256SUMS`. A
  package with no checksum entry, or a mismatch, is refused and
  the download deleted. An unverified package is never left
  lying around looking usable.
- **Stage.** A verified package is staged with a manifest
  (version, checksum, previous version). Staging refuses a
  version that is not newer than the running one.
- **Install.** Only from your explicit action. System packages
  (`.deb`, `.dmg`) install through the operating system, with
  the command shown. A zip or tarball build installs into the
  DeskDora-owned install directory: the current version moves to
  a backup slot first, the new one unpacks, and DeskDora
  restarts. If unpacking fails, the backup is restored before
  the error is shown, so the install is never left half-updated.
- **Roll back.** The previous version is kept. Rolling back is
  one explicit action in Settings, or `updater.rollback(...)`
  from Python; it restores the kept version and restarts. The
  version it replaced is kept aside for manual recovery.

## Launch at login

Off by default, switchable in onboarding and Settings
(`updater.set_launch_at_login`). It writes exactly one
well-known entry per platform, and turning it off removes it:

- Linux: `~/.config/autostart/deskdora.desktop`
- macOS: `~/Library/LaunchAgents/com.deskdora.agent.plist`
  (`RunAtLoad`, no other keys)
- Windows: the `DeskDora` value under
  `HKCU\Software\Microsoft\Windows\CurrentVersion\Run`

The executable path must be absolute. Nothing else is started,
and DeskDora still asks for confirmation before acting, login
start or not.
