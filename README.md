<p align="center"><img src="src/deskdora/static/logo.svg" width="120" alt="DeskDora logo"></p>

# DeskDora

**Desktop agent for Linux, Windows and macOS that operates your computer from tasks you describe in your own words: accessibility-tree grounding, Ollama-powered planning on your own machine, optional cloud planners via your own API key, a phone companion that controls the desktop over your local network, confirmation before actions such as deleting or sending, and an audit log of every action.**

DeskDora is an open-source agent for Linux, Windows and macOS desktops. You type what you want done, for example *"Organise folder ~/Downloads by type"* or *"Fill the form: name=..., email=..., city=... and submit"*, and it does the work itself: opening apps, pressing buttons, filling fields, reading the screen back to you. There are no scripts to write and no macros to record. The accessibility tree is the first source it reads; when a surface exposes no elements, a local OCR fallback reads text from a screenshot on the same machine.

Planning runs on your machine by default, with a local model via Ollama or the built-in planner, which needs no model at all, and nothing leaves the machine by default. Two paths are optional and run online. The first is cloud planners (v3.1): if you add your own API key for a provider and select it, your goal and a text summary of your screen go to that provider, and not otherwise. The phone companion (v3.0) reaches DeskDora over your local network only, behind a pairing PIN, with no cloud relay. That traffic is not encrypted, so it belongs on a trusted home network only. Either way it is the same app, with the same confirmation rules.

DeskDora supports Linux, Windows and macOS. The Linux .deb, the Windows zip and the macOS builds (a .dmg and a zip each for Intel and Apple silicon) are attached to the current release on the [Releases page](https://github.com/Abhisheklang/deskdora/releases); the Intel build targets macOS 12 Monterey and later. The same agent and interface run on each platform, with a driver per operating system: AT-SPI on Linux, UI Automation on Windows, and Accessibility on macOS. Each driver reports its platform status in Diagnostics. The phone companion controls the desktop from a phone on your local network. If the operating system has not granted accessibility or input permission, DeskDora shows a banner with the exact settings steps for that platform before a task starts, with an option to continue on the vision fallback instead.

![DeskDora main window, describe a task and watch every step in the activity feed](docs/screenshots/main-window.png)

## See it in action

A walkthrough of the app: describing a task, then History, Memory search, Settings and the phone companion:

[Watch the DeskDora walkthrough (MP4, 1280x720)](docs/media/deskdora-walkthrough.mp4)

### Screenshots

**History**, every past task as a thread you can reopen:

![DeskDora History, past tasks as reopenable conversation threads](docs/screenshots/history.png)

**Memory and search**, indexed documents, recent activity and element documentation, searched on this machine:

![DeskDora Memory, document search and indexed files](docs/screenshots/memory.png)

**Settings**, including the phone companion address, QR code and paired phones:

![DeskDora Settings, phone companion pairing and local network address](docs/screenshots/settings.png)

**Phone companion**, the desktop watched and controlled from a phone on your local network:

![DeskDora phone companion on a phone, agent state and task controls](docs/screenshots/companion.png)

## How DeskDora works: the accessibility tree, not screenshots

Computer-use agents that work from screenshots have to guess pixel coordinates, and a resized window can break them.

DeskDora reads the desktop through the operating system's **accessibility tree** (AT-SPI on Linux, UI Automation on Windows, Accessibility on macOS): every window, button, text field and menu as a numbered, labelled element. The planner picks an element by number. A button is clicked because it is the button, not because it sits at (412, 308).

When the tree comes back empty, for example on a canvas app or a remote desktop, DeskDora falls back to reading the screenshot with local OCR (tesseract, when installed) and offers the planner numbered text marks. Clicking a mark is a coordinate click, so it always asks for confirmation first. Nothing is uploaded for OCR.

When it cannot proceed, the run stops and says why: element not found, a goal it can't plan, a confirmation denied. It does not click at random and hope.

## Confirmation and control

DeskDora asks before it deletes, sends, submits, or installs anything, and you stay in control of each run:

- **Confirmation**: before an action that deletes, sends, submits, or installs, a dialog shows the step and waits for your answer.
- **Application list**: choose which apps the agent may launch.
- **Stop control**: an always-visible stop button (plus a stop file and signal) that stops the agent before its next step.
- **Audit log**: every run recorded as structured JSONL with a screenshot per step, replayable in the UI.
- **Sandbox mode**: you can run it inside a VM first. That is how it is tested.

## Install DeskDora

Download the build for your system from the [Releases page](https://github.com/Abhisheklang/deskdora/releases):

- **Linux:** `deskdora_3.9.1_amd64.deb` (Ubuntu/GNOME)
- **Windows:** `deskdora-windows-x64.zip`
- **macOS Intel:** `deskdora-macos-intel-x64.dmg` (or the matching `.zip`) for Intel Macs, built for macOS 12 Monterey and later, attached to the current release
- **macOS Apple silicon:** `deskdora-macos-arm64.dmg` (or the matching `.zip`)

The Windows and macOS builds are unsigned, so each system warns on first open. The release notes carry the setup steps for each platform.

**Linux:** install the downloaded package with:

```bash
sudo apt install ./deskdora_3.9.1_amd64.deb
```

Launch **DeskDora** from your applications menu. It starts the local service and opens a native GTK window, no browser involved. The package is self-contained: its Python dependencies are bundled into a private virtualenv, so installation needs no network beyond apt's own archives. (Build it yourself with `packaging/build-deb.sh`.)

**From source on Linux:**

```bash
# System dependencies
sudo apt install python3-pyatspi python3-gi at-spi2-core xdotool scrot \
                 gir1.2-atspi-2.0 gir1.2-gtk-3.0 gir1.2-webkit2-4.1

# DeskDora itself
pip install .               # from a source checkout (not on PyPI)

# Optional: a local LLM planner
ollama pull qwen2.5:1.5b    # DeskDora works without it, too

# Or go online instead: no local model needed: add your own API
# key for a cloud provider in Settings → AI Providers, select it,
# and planning runs online. Everything else stays the same.

# Run one task from the terminal
deskdora run "Organise folder ~/Downloads by type"

# Or start the service (127.0.0.1:8765 by default). For the phone
# companion, turn on local network access in Settings and restart,
# or bind your local network address directly, for example:
# deskdora serve --host 192.168.1.20
# That serves plain HTTP on the local network: trusted home
# network only, never forward the port.
deskdora serve
```

> **Linux session support:** Xorg/X11 ("Ubuntu on Xorg" on the login screen) and Wayland are both supported. A **Wayland driver** (v1.1) works through xdg-desktop-portal, AT-SPI perception, the Screenshot portal (with a ScreenCast/PipeWire fallback), and RemoteDesktop input where the compositor's portal backend implements it (GNOME/KDE do; the wlroots backend does not implement RemoteDesktop at all, and in a headless test session its screencopy format negotiation also blocks capture, the exact probe results ship in the release report). Set `driver` in the config to `linux-wayland` to use it. The Wayland driver probes its real level at runtime, so what it reports is what your compositor actually offers.

## Planners: Ollama, built-in, or cloud

The local planners (Ollama, built-in) run on this computer; the cloud and custom planners run online with your own key. You can switch per task in Settings → AI Providers or the setup wizard; the UI badge and the run log name the planner that did the work.

| Planner | What it is | When it's used |
|---|---|---|
| `ollama` | A local LLM (default `qwen2.5:1.5b`) writes a JSON step plan; every plan is validated against an action allow-list before anything runs | `deskdora run --planner ollama`, or auto mode when a server is reachable |
| `builtin` | A deterministic, rule-based planner with a small documented grammar (organise folders, settings toggles, form fills, article fact-finding, PDF→spreadsheet, open/click/type/press chains) | Offline, modest hardware, tests & benchmark |
| cloud providers | 19 named cloud providers (OpenAI, Google Gemini, Anthropic Claude, DeepSeek, Groq, Mistral, OpenRouter, xAI, Cohere, Azure OpenAI, …) plus the two local servers (Ollama, LM Studio), 21 built-in presets in all, over four wire protocols, using **your own API key** | Settings → AI Providers; select the provider as the planner |
| plan providers | ChatGPT plan through the signed-in Codex CLI, or Claude plan through the signed-in Claude Code CLI. No API key; DeskDora never asks for your password or reads the CLI credential files, and the CLI runs with its tools disabled | Settings, Plan providers; select the plan as the planner |
| custom | Your own endpoint: a name, a base URL, a protocol (OpenAI-compatible / Anthropic / Gemini-style) and a model ID | Settings → AI Providers → Custom provider, or the setup wizard |

Cloud and custom planners are off by default and entirely optional, they exist for machines without a local model. Keys live only in the system keyring when one works, otherwise in an encrypted file, are masked everywhere in the UI and API, and the active planner, local, cloud or custom, is badged in the UI and recorded in the run log. No silent substitution: free-form goals the built-in planner can't parse are refused honestly rather than improvised.

## Features

### The app and the run

- **Three modes**: Guide draws and explains on screen and never acts. Drive acts with the pointer and keyboard. Background acts inside one bound app through its accessibility actions, so the pointer stays put and your focus is untouched; where a platform cannot act in the background, the step is refused with the reason instead of being done in the foreground
- **Guide drawings**: points, boxes, highlights, arrows, labels and answer cards drawn over the app you are looking at, with copy and dismiss on each card. Drawings never cover a password field, and Esc once clears them
- **Desktop app**: a native GTK/WebKit window, not a browser tab: give the agent a task and follow every step in the activity feed while it works
- **Offline or online, per task**: plan on this computer (Ollama or the built-in planner) or online through a cloud provider with your own API key; the planner that ran is badged in the UI and written into every run log
- **First-run setup wizard** (v3.6.0): your name, light or dark theme, your AI (the offline/online choice explained *before* you pick), and how confirmation works. Every step can be skipped; re-run it any time from Settings
- **Light and dark themes** (v3.5.0): the whole app, floating window and companion included; light is the default, the original dark Control Room theme is one switch away
- **Whole-desktop control**: file manager, settings, browser, office apps, terminal: anything that exposes an accessibility tree
- **Grounding: accessibility tree first**: the planner picks numbered elements from the tree. When the tree is empty, local OCR marks from a screenshot are offered instead, and clicking one always confirms first
- **Drivers**: Linux X11 (AT-SPI + xdotool), Linux Wayland (AT-SPI + xdg-desktop-portal; its real level depends on the compositor and is probed at runtime), Windows (UI Automation) and macOS (Accessibility). Each driver reports what it implements and its platform status in Diagnostics
- **Instant commands**: short commands such as scroll down, next tab, zoom in, open calculator and again run at once, with no model call, through the same mode, risk and confirmation checks as a planned step
- **Streaming steps**: with a streaming planner, each validated step runs as it arrives instead of waiting for the whole plan
- **Chat history** (v3.2): every past task as a conversation thread: your goal, the plan, each step, the result. Searchable, reopenable, with *Run again* and delete
- **Task queue** (v3.2): line up several tasks and they run in order, each with its own planner, status and history thread. One desktop has one pointer and one keyboard, so queued tasks take turns, the queue never pretends to run things in parallel. Pause, reorder, remove; the stop control pauses the whole queue
- **Freeze, resume, reset** (v3.2): pause a run at a step boundary (never mid-action) from the app, the companion or the floating window. After a kill, *Resume* continues the queue, a killed run is never fake-resumed; it restarts cleanly or not at all
- **Compact surface**: a tray or menu-bar surface where the desktop has one, and a compact window where it does not, with ask, talk, mode, status, recent tasks, stop, and the sending indicator
- **Floating control window** (v3.2): a small always-on-top window while the agent works: task, progress %, step x/y, Stop / Freeze / Resume / Reset. It hides when idle and never takes keyboard focus
- **Completion response** (v3.7.2): a finished run answers: a WORK DONE card in the Run view (goal, step count, time taken) and a DONE state in the floating window, until you dismiss it or start the next task. Success only, a failed or stopped run never shows it
- **Edge light** (v3.2): a neon border around the screen edges while the agent works: lime while running, amber when it needs you or is frozen, off when idle. Pure paint, its input shape is empty, so it can never steal a click. Single, double or flowing styles, or off, in Settings
- **Time estimates** (v3.4): before a run, an estimate from your own history ("~2 min · ~140 steps, based on 3 previous runs"), or an honest "no estimate yet". During a run, the floating window and companion show a labelled remaining-time estimate
- **Desktop notifications** (v3.4): one system notification per event: run completed or failed, confirmation waiting, queue finished (a single summary), connection problems. Master switch plus per-event toggles

### From your phone

- **Phone companion** (v3.0): a mobile web companion served on your local network: status, confirmations, stop. A PIN guards any non-local control; there is no cloud relay and no account. The phone controls the desktop; the desktop never controls the phone
- **Companion, full remote** (v3.2): live progress (planner + model, step x/y, %), the same Freeze / Resume / Reset / Stop controls as the desktop, browsable history threads, MCP status, memory search, proactive proposals, sandbox takeover and cost caps. That list is the whole companion scope: settings, providers, disclosure consent, backups, API keys, sandbox start/stop and deletes are desktop or API-key actions, and the PIN cannot reach them
- **Companion screen share** (v3.2): a paired phone can watch the desktop screen, view-only, at a monitoring-grade few frames per second. Off by default; the app shows a SCREEN SHARED indicator while anyone is watching, and the stream serves nothing while it is off. Companion-side only, the app itself has no live view
- **New task from the phone** (v3.4): start or queue a goal from the companion, with the same planner, confirmations and autonomy rules as a desktop-typed task

To pair a phone: in Settings, under Proactive & Companion, set a companion PIN (at least 8 characters), turn on **Phone companion on local network**, save, and restart DeskDora so it binds the local network address. Settings then shows the phone address and a QR code; open that address on the phone and enter the PIN. Turning the companion off, changing or removing the PIN, or disconnecting paired phones in Settings ends phone sessions at once. Companion traffic on the local network is not encrypted, so use it only on a trusted home network, never on shared or public Wi-Fi, and never forward the port. PIN and session access is refused from non-local-network addresses.

### Confirmation and control

- **Confirmation pill**: the confirmation shows a plain summary, the risk verdict for the step, and a countdown. Hovering pauses the countdown, Enter confirms, Esc cancels, and no answer before the countdown ends means no. Confirmation cannot be switched off
- **Risk verdicts**: every step is scored before it runs. A risky target such as Delete, Send, Submit or Pay always asks, even in a free-run autonomy category, and hard-denied steps never run
- **Takeover and Esc**: moving the pointer further than the tolerance you set pauses a run until you resume it. Esc once dismisses drawings and answer cards; Esc twice stops the run and releases held keys and buttons
- **Per-category autonomy** (v3.0): files / apps / web / messages / money, each set to run, ask first, or not run, applied to every action. Money actions always ask first
- **Features panel** (v3.2): Settings → Features has a master switch for every major feature: floating window, edge light, companion, screen share, voice, proposals, MCP, API access, UI animations. Off stops the machinery, not just the UI. Confirmation before deleting, sending, submitting or installing, and before money actions, always stays on
- **Per-app permissions** (v3.3): a list in Settings → App permissions of apps the agent should not use. Steps targeting a listed app are skipped, with the reason in the log. Password managers are offered as suggestions, never imposed
- **Dry-run plan approval** (v3.3): tick *Review plan first* (or set it as the default) and the plan appears as readable steps before anything runs. Untick steps and the engine skips them; the log records them as skipped by you
- **Undo for file actions** (v3.3): file moves are journaled with hashes; History → *Undo file changes* puts everything back. Files that changed since the run are reported as conflicts, never overwritten
- **Focus guard** (v1.1): the agent refuses to type into the wrong window instead of following focus blindly
- **Audit log**: every run as structured JSONL with a screenshot per step and step-by-step replay in the UI. History shows a timing table for each run, and Copy log puts a plain-text, secret-scrubbed summary on the clipboard for a bug report
- **Password and clipboard care**: password field values are never read, listed, logged or sent, on any platform or in the controlled browser. Password managers are refused as targets. Clipboard reads are scrubbed of secret-shaped text and trimmed to a size limit before they are stored. Screenshot metadata is stripped on every capture path

### The brain

- **What is sent, and to whom**: a persistent indicator names the recipient, for example on this device with nothing sent, or the provider and host your screen and task go to. Choosing a remote planner shows a disclosure listing exactly what a request can carry, and a run that would send data does not start until you agree. Switching to a different provider or host asks again, and consent can be withdrawn in Settings
- **Model catalog**: provider model lists are fetched, cached for a day, and filterable by vision, tool calling, tested models and name, with the source of the list shown
- **Connection pop-ups** (v3.3): if an Ollama or cloud planner can't be reached, the run stops before it starts and the app says why: invalid key, rate limited, model not found, Ollama isn't running. Retry, *Use the built-in planner instead*, or *Open provider settings*, the planner is never switched silently, and the companion shows the same state
- **Planner error page** (v3.7.0): a setup problem no retry will fix (unsupported provider or model, a model that isn't downloaded, a missing or rejected API key) opens a full page before the run starts, with the fix on it. Your settings are never changed behind the error
- **Model downloads, with real progress** (v3.7.2): pulling a model shows the downloaded size, the total and the percentage. Models already in Ollama appear under *Already downloaded* and can be picked with no download. A .gguf file obtained elsewhere can be added from disk, DeskDora reads only its header and shows what it found before Ollama loads it
- **Ask about my screen** (v3.3): a read-only question box on the Run view. Answers come from the accessibility tree, labelled with the provider and model that produced them; the built-in planner answers with simple on-screen text lookups and says so
- **Failure self-recovery** (v3.3): when a step fails, the agent re-observes and tries one alternative (a fresh element match, a focus retry, a scroll into view), logging the failure, the alternative and the outcome. One attempt only, a second failure ends the step as failed
- **Resident memory** (v2.0): places, apps and habits learned from successful runs, consulted by the planner ("Organise folder my messy by type"), inspectable and deletable in the Memory view
- **Voice**: spoken progress updates via offline TTS, and transcription through local engines by default or a cloud provider you choose, with language, microphone, push-to-talk shortcut, spoken-reply voice and rate in Settings. Cloud transcription names its recipient and needs the same disclosure agreement before audio is sent
- **Proactive proposals** (v3.0): when a watched folder fills with loose files, DeskDora proposes an organise, and only executes it unasked if the files category is set to free-run
- **Teach a routine** (v3.3): save a finished run as a routine and its folder paths become parameters with the original values as defaults, so the routine works for the next folder, not just the recorded one
- **Routines** (v3.3): describe one ("every morning organise my Downloads") and DeskDora drafts the goal and the schedule for your confirmation. Descriptions it can't read are refused honestly, not guessed at
- **Scheduled routines** (v2.0): re-run a routine in one click, on a cron schedule, or on a folder-change trigger. Stored on your machine
- **Template gallery** (v3.4): ready tasks (organise Downloads, rename photos by date, PDF table → spreadsheet, tidy the Desktop, empty the trash) that load as editable goals and run through the normal planner and confirmation, plus your own templates saved from history runs
- **Diagnostics** (v3.4): a dedicated view that measures this machine live: session type (Xorg/Wayland), compositor, the accessibility tree's health per app, portal availability, provider connectivity, overlay capability, with a one-click plain-text summary for support. Nothing is hard-coded
- **Run report export** (v3.3): any run in History exports as one self-contained HTML report: goal, planner, steps, screenshots, timings. Viewable offline, printable to PDF
- **Sound tones** (v3.3, reworked v3.7.2): a tone when a run completes, fails, waits for confirmation, the queue finishes, and more. Ten tones synthesised in the app window (no sound files ship with DeskDora), each event with its own picker and preview in Settings → Sounds, plus a master switch and volume
- **Global hotkey** (v3.7.3): Ctrl+Alt+D (re-recordable in Settings) summons the DeskDora window from anywhere on the desktop, goal box focused. X11, while DeskDora is running
- **Backup & restore** (v3.7.3): export settings, providers, routines and templates as one file and import them on another machine. API keys are never written into a backup; an import previews what will change, asks first, and snapshots your current setup so it can be restored
- **Benchmark**: 25 standard desktop tasks, every result checked against the task's end state; the published results in [BENCHMARK.md](BENCHMARK.md) are from v3.0.0, failures included

### More ways to work

- **Browser DOM grounding**: with the optional Playwright extra, DeskDora can open a page in a controlled browser and read its elements from the DOM. Navigation, clicks and typing in that browser go through the same confirmation gate as desktop actions, and password fields are refused
- **MCP client**: DeskDora can call tools on MCP servers you configure in `mcp-servers.json`. The planner sees the configured tools, mutating calls ask for confirmation with the arguments shown, and tool results are treated as untrusted data
- **Skills, plugins and hooks**: add-ons live in a folder in the data directory and are off until you enable them and grant their declared permissions. Skills are instructions the planner reads, plugins contribute skills and routine templates, and hooks run one command on a run event (started, finished, confirmation needed, stopped)
- **Webhooks**: outbound deliveries tell another program about run events, signed so the receiver can verify them. A signed inbound webhook can start a task or stop the agent; it can never approve anything, and the run it starts still pauses for the usual confirmations
- **Demonstration replay**: a finished run can be recorded as a demonstration and replayed later with no model calls. Deleting, sending and money steps confirm again on every replay
- **Reflection and exactly-once writes**: after a step, DeskDora can check the screen again and report whether the step did what it claimed. Write steps can be recorded in a ledger so a retry or replan does not send, submit or pay twice
- **Planning depth**: token and cost budgets with caps in Settings, steering a run while it works, structured questions when the agent needs a decision, a no-progress circuit breaker, and task graphs split across subagents on the same desktop
- **Knowledge search**: index documents and search them, past runs, help text and element documentation from the Memory view, with answers that cite their sources. Web search works through a provider you configure, and stays off until you do
- **Sandbox desktop**: a nested desktop session with its own home folder, checkpoints you can snapshot and restore, and a takeover control that pauses the agent so a person can drive
- **Benchmark harness**: desktop task specs and local fixture tasks, scored by checks against the end state, runnable from the Benchmark view or the command line
- **Doctor, updater and credentials**: `deskdora doctor` reports what is wrong and the fix, the update check verifies a downloaded package against the checksum in the same release, which detects corruption, and leaves installing to you; verify the provenance attestation before installing, and provider keys live in the system keyring when one works, otherwise in an encrypted file, and the companion PIN is stored only as a hash
- **Python SDK**: a small client for the local service, for scripts that want to start tasks and read status with the same limits as the UI

## Programmatic access: API key & MCP

**API key.** Settings → Access → *Generate key* shows a key once; only its hash is kept. Present it as `X-Api-Key: <key>` (or an `Authorization: Bearer <key>` header) to call the HTTP API from scripts and other tools, start runs, read status and run logs, and change settings. One limit stays: an API key cannot approve a confirmation or a plan, and cannot loosen a category set to never. Approvals happen on the desktop or the paired phone companion. The API key is otherwise a full-scope owner credential, unlike the companion PIN, which is limited to the companion scope above, so treat it like a password. Revoking it takes effect immediately.

**MCP server.** `deskdora-mcp` is a stdio MCP server. It talks to the running DeskDora service, so an MCP client gets exactly the powers of the UI, and the same limits: a run it starts still pauses for confirmation, still obeys the autonomy policy, and still stops from the stop control. To connect an MCP client, add:

```json
{
  "mcpServers": {
    "deskdora": {
      "command": "deskdora-mcp",
      "env": { "DESKDORA_URL": "http://127.0.0.1:8765" }
    }
  }
}
```

Tools: `run_task`, `get_status`, `list_runs`, `get_run_log`, `approve_confirmation`, `deny_confirmation`, `stop`, `observe`, `act`, `point`, `decide`, `set_mode`. The `approve_confirmation` tool always refuses, and the service refuses approvals that arrive marked as MCP; approvals happen in the app or on the companion. An API key cannot approve a confirmation or a plan either, so holding the key does not turn a tool into its own approver. On the same computer the MCP server needs no key, because loopback is already trusted.

## FAQ

**Is DeskDora free?**
Yes. DeskDora is open source under the MIT licence. No account, no subscription, no telemetry. If you use a cloud planner, you bring your own API key and pay that provider directly, DeskDora itself charges nothing.

**Does DeskDora work offline?**
With a local planner, yes: Ollama and the built-in planner run entirely on your machine, and nothing leaves the machine by default. Cloud planners are an opt-in extra for machines without a local model, they only ever see your goal and a text summary of your screen, and only when you select one.

**Which platforms are supported?**
Linux, Windows and macOS. The current release has a .deb for Ubuntu/GNOME, a zip for Windows, and a .dmg and a zip each for Intel Macs (built for macOS 12 Monterey and later) and Apple silicon Macs. On Linux, Ubuntu 22.04 / 24.04 with GNOME works on Xorg and Wayland (through xdg-desktop-portal, at a level that depends on the compositor's portal backend), and other AT-SPI desktops (KDE, Cinnamon) use the same driver.

**How is DeskDora different from screenshot-based computer-use agents?**
Those agents run in the cloud and steer a browser or a virtual machine by guessing pixel coordinates from screenshots. DeskDora is software on your own machine that operates your real desktop apps, file manager, settings, office, terminal, by clicking labelled accessibility elements, not coordinates. With a local planner, nothing is sent anywhere.

**Can I control DeskDora from my phone?**
Yes. The phone companion controls the desktop from your phone. It is a web page served on your local network, no app to install, no cloud relay. Pair it with a PIN and you get live progress, history, screen share, and the full remote: start or queue tasks, freeze, resume, reset, stop, and answer confirmations from the phone. Settings, providers, backups and API keys stay on the desktop. Companion traffic is not encrypted, so keep it on a trusted home network.

**What stops it from deleting or sending something by mistake?**
DeskDora asks for confirmation before it deletes, sends, submits or installs anything. Autonomy rules per category (files, apps, web, messages, money) apply to every action, and money actions always ask. A stop control and a complete audit log let you stop a run and review every action, and file moves can be undone.

**Which AI models can DeskDora use?**
Any Ollama model locally (the default is `qwen2.5:1.5b`), LM Studio, 19 cloud providers with your own API key, a ChatGPT or Claude plan through its signed-in CLI, or a custom endpoint speaking an OpenAI-compatible, Anthropic or Gemini-style protocol. Or no model at all: the built-in planner handles a defined set of everyday tasks deterministically.

## Development

```bash
python3 -m venv --system-site-packages .venv   # pyatspi is a system pkg
.venv/bin/pip install -e .[dev]
.venv/bin/pytest
deskdora bench          # full benchmark (needs a live X session)
```

## Licence

MIT. See [LICENSE](LICENSE).
