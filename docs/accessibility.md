# Accessibility

DeskDora is operated by looking at a screen, often while it works
on another window. The interface has to stay readable and
operable for people using screen readers, keyboard only, large
text, or reduced-motion and high-contrast system settings.

## Contrast, tested

The palette lives in `src/deskdora/static/index.html` as CSS
custom properties, one set per theme. `tests/test_skydive_repo.py`
parses those tokens and checks WCAG contrast ratios on every
run, so a palette edit that drops below the line fails CI
instead of reaching a user.

Rules the test enforces:

- Body and secondary text (`--text`, `--text2`) reach at least
  4.5:1 on the void, panel and rail surfaces, both themes.
- Accent and status text (`--lime-ink`, `--mustard-ink`, `--ok`,
  `--bad`) reaches at least 4.5:1 on void and panel. The bright
  brand fills (`--lime`, `--mustard`) are fills only, always
  paired with near-black ink at over 13:1, never used as text on
  a light surface.
- Muted meta text (`--text3`) is used only for large or
  non-essential labels, never for information the user must act
  on. State is never carried by `--text3` alone: the recipient
  indicator, the state pill and the confirmation dialog all use
  full-strength text. One known shortfall: dark `--text3`
  (`#5C5C5B`) measures 2.95:1 on the panel, just under the 3:1
  line for large text. Raising it to `#636362` or lighter closes
  that gap; the test floor stops it slipping further meanwhile.

Measured ratios for the shipped palette are printed by the test
on failure; the light theme's weakest body pair is `--text2` on
the rail at about 6.1:1, and the dark theme's weakest is
`--bad` on the panel at about 5.5:1.

## System settings

- **Reduced motion** is honoured (`prefers-reduced-motion`), and
  the Features panel animation switch complements it.
- **Increase contrast** (`prefers-contrast: more`): hairlines
  and muted text step up to full-strength tokens, focus outlines
  thicken. The recipient indicator and confirmation dialog keep
  their wording; nothing becomes colour-only.
- **Reduce transparency** (`prefers-reduced-transparency`):
  translucent panels and overlays render on solid surfaces.
- **Forced colours** (`forced-colors: active`, Windows High
  Contrast): controls keep visible borders and text in system
  colours; the state pill and indicator remain readable as text.
- **Large text**: layouts are responsive and text wraps rather
  than clips at phone, tablet and desktop widths.

## Screen readers and keyboard

- Every control carries a label; decorative art is hidden from
  assistive technology (`aria-hidden`).
- State changes that matter (listening, working, waiting for
  you, paused, error, done) are announced, not only coloured.
  The sending indicator's accessible name is its visible text,
  naming the recipient.
- The confirmation dialog is keyboard operable: confirm and
  cancel are reachable and labelled, focus lands in the dialog,
  and a timeout means no.
- Custom pickers (dropdowns, date and time) are built in the
  app's own design and must stay keyboard operable with visible
  focus. Native select and date popups are not used.

## Checking a UI change

Screenshot the changed screens at phone, tablet and desktop
widths and inspect them. Read the browser and server logs for
each screen. If the change touches the palette, the contrast
test is the gate; do not adjust its thresholds to pass.
