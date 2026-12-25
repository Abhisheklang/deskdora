"""DeskDora command line.

  deskdora run "<goal>"     run one goal on the desktop
  deskdora tasks            list the built-in gate/benchmark tasks
  deskdora bench            run the benchmark suite
  deskdora serve            start the web UI service (127.0.0.1:8765)
  deskdora doctor           check this machine and say what to fix
  deskdora update-check     ask GitHub about new releases (installs nothing)
  deskdora mcp              list configured MCP servers and their tools
  deskdora plugins          list skills, plugins, and hooks
  deskdora models           list provider models (--vision/--tools)
  deskdora replay <run>     replay a run log in dry-run, with timing

Every subcommand accepts --config <file.toml> and repeatable
--key-env vendor=ENV_NAME. Config files name environment variables
for keys; they never store key values.
"""
from __future__ import annotations
import logging

import argparse
import json
import os
import re
import sys
import time

from .agent import Agent
from .audit import RunLog
from .planners import get_planner
from .safety import (AllowList, ConfirmationGate, KillSwitch,
                     terminal_policy)
from .protocol import (ProtocolError, load_toml_config,
                       read_timing_jsonl)
from .tasks import base_known_apps, gate_tasks

log=logging.getLogger(__name__)


def default_runs_dir():
    return os.environ.get(
        "DESKDORA_RUNS_DIR",
        os.path.expanduser("~/.local/share/deskdora/runs"))


def default_memory():
    from .memory import MemoryStore
    data_dir = os.environ.get(
        "DESKDORA_DATA_DIR",
        os.path.expanduser("~/.local/share/deskdora"))
    return MemoryStore(os.path.join(data_dir, "memory.json"))


def parse_key_env(pairs):
    """--key-env vendor=ENV_NAME, repeatable. Names only: a value
    that is not a plausible environment variable name is refused,
    so a real key pasted here by mistake is not stored or echoed."""
    mapping = {}
    for pair in pairs or []:
        vendor, sep, name = str(pair).partition("=")
        vendor, name = vendor.strip().lower(), name.strip()
        if not sep or not vendor \
                or not re.fullmatch(r"[A-Z][A-Z0-9_]*", name):
            raise ProtocolError(
                f"--key-env expects vendor=ENV_NAME, got {pair!r}. "
                "Name the environment variable; never paste the key.")
        mapping[vendor] = name
    return mapping


def load_cli_config(args):
    """(config, key_env mapping) for one invocation. Raises
    ProtocolError with a plain message on a bad file or flag."""
    config = load_toml_config(explicit=getattr(args, "config", None))
    key_env = dict(config.values.get("keys", {}))
    key_env.update(parse_key_env(getattr(args, "key_env", None)))
    return config, key_env


def _config_or_exit(args):
    try:
        return load_cli_config(args)
    except ProtocolError as exc:
        print(f"deskdora: {exc}", file=sys.stderr)
        raise SystemExit(2)


def _data_dir():
    return os.environ.get(
        "DESKDORA_DATA_DIR",
        os.path.expanduser("~/.local/share/deskdora"))


# Model catalog: curated registry lists, live refresh when asked,
# a 24-hour cache, and a tested mark once doctor ping proves a
# provider and model actually answer.
_VISION_HINTS = ("gpt-4o", "gpt-4.1", "gemini", "claude", "qwen2.5-vl",
                 "qwen2-vl", "llava", "vision", "pixtral", "o4-")
_NO_TOOLS_HINTS = ("deepseek-reasoner", "sonar", "whisper")


def model_capabilities(provider_id, model):
    name = str(model).lower()
    return {
        "vision": any(h in name for h in _VISION_HINTS)
        or provider_id == "gemini",
        "tools": not any(h in name for h in _NO_TOOLS_HINTS),
    }


def _tested_models_path():
    return os.path.join(_data_dir(), "tested-models.json")


def load_tested_models(path=None):
    try:
        with open(path or _tested_models_path()) as fh:
            data = json.load(fh)
        return set(data) if isinstance(data, list) else set()
    except (OSError, ValueError):
        return set()


def mark_model_tested(provider_id, model, path=None):
    path = path or _tested_models_path()
    tested = load_tested_models(path)
    tested.add(f"{provider_id}:{model}")
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as fh:
            json.dump(sorted(tested), fh)
    except OSError as _exc:
        log.warning('suppressed error in cli: %s',_exc)
    return tested


def _models_cache_path():
    return os.path.join(_data_dir(), "models-cache.json")


def list_models(provider=None, vision=False, tools=False,
                refresh=False, key_env=None, environ=None,
                fetcher=None, cache_path=None, now=None):
    """Catalog rows: provider, model, vision, tools, tested,
    source (curated, live or cache). Refresh asks the provider;
    a failed refresh falls back to the curated list and says so
    in the row source instead of pretending."""
    from .planners import PROVIDER_REGISTRY
    environ = environ if environ is not None else os.environ
    key_env = key_env or {}
    now = now if now is not None else time.time()
    cache_path = cache_path or _models_cache_path()
    cache = {}
    try:
        with open(cache_path) as fh:
            cache = json.load(fh)
    except (OSError, ValueError):
        cache = {}
    tested = load_tested_models()
    rows = []
    for pid, spec in PROVIDER_REGISTRY.items():
        if provider and pid != provider:
            continue
        models, source = list(spec["models"]), "curated"
        cached = cache.get(pid) or {}
        if cached.get("models") \
                and now - cached.get("fetched_at", 0) < 86400 \
                and not refresh:
            models, source = list(cached["models"]), "cache"
        elif refresh:
            live = None
            try:
                if fetcher is not None:
                    live = fetcher(pid)
                else:
                    live = _fetch_provider_models(
                        pid, key_env, environ)
            except Exception:
                live = None
            if live:
                models, source = list(live), "live"
                cache[pid] = {"models": models, "fetched_at": now}
                try:
                    os.makedirs(os.path.dirname(cache_path),
                                exist_ok=True)
                    with open(cache_path, "w") as fh:
                        json.dump(cache, fh)
                except OSError as _exc:
                    log.warning('suppressed error in cli: %s',_exc)
            else:
                source = "curated (refresh failed)"
        for model in models:
            caps = model_capabilities(pid, model)
            if vision and not caps["vision"]:
                continue
            if tools and not caps["tools"]:
                continue
            rows.append({"provider": pid, "label": spec["label"],
                         "model": model, "vision": caps["vision"],
                         "tools": caps["tools"],
                         "tested": f"{pid}:{model}" in tested,
                         "default": model == spec["default_model"],
                         "source": source})
    return rows


def _fetch_provider_models(provider_id, key_env, environ):
    from .planners import make_provider_planner
    settings = {}
    env_name = (key_env or {}).get(provider_id)
    if env_name:
        settings["api_key"] = environ.get(env_name, "")
    planner = make_provider_planner(provider_id, settings=settings)
    if planner is None or not hasattr(planner, "fetch_models"):
        return None
    return planner.fetch_models()


def ping_provider(spec, key_env=None, environ=None, pinger=None):
    """Doctor ping for one provider[:model]. Returns (ok, detail).
    The key comes from the named environment variable only."""
    provider_id, _, model = str(spec).partition(":")
    provider_id = provider_id.strip().lower()
    model = model.strip()
    if pinger is not None:
        return pinger(provider_id, model)
    from .planners import PROVIDER_REGISTRY, make_provider_planner
    if provider_id not in PROVIDER_REGISTRY:
        return False, (f"unknown provider {provider_id!r}; "
                       "run: deskdora models")
    environ = environ if environ is not None else os.environ
    settings = {}
    env_name = (key_env or {}).get(provider_id)
    if env_name:
        if not environ.get(env_name):
            return False, (f"{env_name} is not set in the "
                           "environment")
        settings["api_key"] = environ[env_name]
    if model:
        settings["model"] = model
    planner = make_provider_planner(provider_id, settings=settings)
    if planner is None:
        return False, f"cannot build a planner for {provider_id}"
    if hasattr(planner, "test_connection"):
        return planner.test_connection()
    available = planner.available() \
        if hasattr(planner, "available") else False
    return bool(available), (
        f"{provider_id} answered" if available
        else f"{provider_id} did not answer")


def build_agent(goal, planner_mode="auto", model="qwen2.5:1.5b",
                runs_dir=None, max_steps=400,
                known_apps=None, on_event=None, allow_apps=None,
                driver=None, memory=None, autonomy=None,
                **_rejected):
    if _rejected:
        # auto_approve and friends are confirmation off switches.
        # They do not exist in shipped paths.
        raise TypeError(
            "unsupported build_agent options: "
            + ", ".join(sorted(_rejected)))
    apps = base_known_apps()
    if known_apps:
        apps.update(known_apps)
    providers = customs = None
    try:
        from .server import load_config as _load_cfg
        _cfg = _load_cfg()
        providers = _cfg.get("providers")
        customs = _cfg.get("custom_providers")
    except Exception as _exc:
        log.warning('suppressed error in cli: %s',_exc)
    planner, mode_label = get_planner(planner_mode, model=model,
                                      known_apps=apps,
                                      memory=memory or default_memory(),
                                      providers=providers,
                                      customs=customs)
    if autonomy is None:
        # CLI runs honour the same per-category policy the service
        # uses (stored in the shared config file); anything invalid
        # falls back to None = legacy all-confirm behaviour.
        try:
            from .autonomy import AutonomyPolicy
            from .server import load_config
            autonomy = AutonomyPolicy(load_config().get("autonomy"))
        except Exception:
            autonomy = None
    kill = KillSwitch()
    if kill.is_tripped():
        raise RuntimeError(
            "the kill switch is tripped; resume it explicitly "
            "before starting a run")
    policy = terminal_policy()
    gate = ConfirmationGate(policy)
    run_log=RunLog(runs_dir or default_runs_dir(),goal,mode_label)
    return Agent(planner,mode_label,gate,kill,AllowList(allow_apps),run_log, max_steps=max_steps, on_event=on_event, driver=driver,
                 autonomy=autonomy)


def cmd_run(args):
    config, key_env = _config_or_exit(args)
    goal = getattr(args, "text", None) or args.goal
    if getattr(args, "voice_file", None):
        if not os.path.isfile(args.voice_file):
            print(f"deskdora: voice file not found: "
                  f"{args.voice_file}", file=sys.stderr)
            return 2
        try:
            from .voice import transcribe
            goal = transcribe(args.voice_file).strip() or goal
        except Exception as exc:
            print(f"deskdora: cannot transcribe the voice file: "
                  f"{exc}", file=sys.stderr)
            return 1
    if not goal:
        if getattr(args, "voice", False):
            print("deskdora: live voice capture runs in the app; "
                  "from the terminal use --voice-file <audio> or "
                  "--text", file=sys.stderr)
        else:
            print("deskdora: give a goal, --text, or --voice-file",
                  file=sys.stderr)
        return 2
    planner = getattr(args, "provider", None) or args.planner
    if planner == "auto":
        planner = config.get("brain", "provider", "auto")
    model = args.model or config.get("brain", "model") \
        or "qwen2.5:1.5b"
    max_steps = getattr(args, "max_turns", None) or args.max_steps \
        or config.get("brain", "max_turns", 400)
    # Capture and lane choices travel by environment so the stream
    # and provider layers read one place. Keys are not among them:
    # only the variable names are recorded.
    for env_name, value in (
            ("DESKDORA_CAPTURE_FPS", getattr(args, "fps", None)
             or config.get("capture", "fps")),
            ("DESKDORA_DISPLAY", getattr(args, "display", None)),
            ("DESKDORA_CAPTURE_BACKEND",
             getattr(args, "capture_backend", None)
             or config.get("capture", "backend")),
            ("DESKDORA_DECIDER", getattr(args, "decider", None)
             or config.get("brain", "decider")),
            ("DESKDORA_POINTER", getattr(args, "pointer", None)
             or config.get("brain", "pointer")),
            ("DESKDORA_STT", getattr(args, "stt", None)
             or config.get("speech", "stt")),
            ("DESKDORA_SPEECH_LANGUAGE",
             getattr(args, "speech_language", None)
             or config.get("speech", "language"))):
        if value is not None:
            os.environ[env_name] = str(value)
    exclude = list(getattr(args, "exclude_app", None) or []) \
        or config.get("capture", "exclude_apps", [])
    if exclude:
        os.environ["DESKDORA_EXCLUDE_APPS"] = ",".join(exclude)
    if getattr(args, "no_tap", False):
        os.environ["DESKDORA_NO_TAP"] = "1"
    memory = default_memory()
    agent = build_agent(goal, planner_mode=planner,
                        model=model,
                        runs_dir=args.runs_dir, max_steps=max_steps,
                        memory=memory)
    if getattr(args, "dry_run", False) and not getattr(
            args, "live", False):
        try:
            plan = agent.build_plan(goal)
        except Exception as exc:
            print(f"DeskDora cannot plan here: {exc}",
                  file=sys.stderr)
            return 1
        from .safety import scrub_for_log
        print(json.dumps(scrub_for_log(
            {"dry_run": True, "goal": goal, "plan": plan}),
            indent=2, default=str))
        print("dry run: no input was posted", file=sys.stderr)
        return 0
    try:
        result = agent.run(goal)
    except RuntimeError as exc:
        # Missing desktop stack (no pyatspi / no desktop session):
        # say so plainly instead of dumping a traceback.
        print(f"DeskDora cannot run here: {exc}", file=sys.stderr)
        return 1
    try:
        from .memory import learn_from_log
        learn_from_log(memory, agent.log.dir, result.get("status", ""))
    except Exception as _exc:
        log.warning('suppressed error in cli: %s',_exc)
    if not getattr(args, "quiet", False):
        print(json.dumps(result, indent=2, default=str))
        print(f"run log: {agent.log.dir}", file=sys.stderr)
    return 0 if result["status"] == "success" else 1


def cmd_tasks(_args):
    for task in gate_tasks():
        print(f"{task.id:18s} {task.title}")
    return 0


def cmd_bench(args):
    from .benchmark import run_benchmark
    try:
        return run_benchmark(
            planner_mode=args.planner, model=args.model,
            limit=args.limit,
            isolated_desktop=bool(
                getattr(args, "isolated_desktop", False)))
    except RuntimeError as exc:
        print(f"DeskDora cannot run here: {exc}", file=sys.stderr)
        return 1


def cmd_serve(args):
    config, _key_env = _config_or_exit(args)
    for env_name, value in (
            ("DESKDORA_PROVIDER", getattr(args, "provider", None)
             or config.get("brain", "provider")),
            ("DESKDORA_DECIDER", getattr(args, "decider", None)
             or config.get("brain", "decider")),
            ("DESKDORA_STT", getattr(args, "speech", None)
             or config.get("speech", "stt")),
            ("DESKDORA_POINTER", getattr(args, "pointer", None)
             or config.get("brain", "pointer"))):
        if value:
            os.environ[env_name] = str(value)
    from .server import serve
    # No explicit host: serve() decides (loopback, or the LAN
    # address when phone companion local network access is on).
    serve(host=args.host or config.get("serve", "host", None),
          port=args.port or config.get("serve", "port", 8765))
    return 0


def cmd_models(args):
    _config, key_env = _config_or_exit(args)
    rows = list_models(provider=args.provider, vision=args.vision,
                       tools=args.tools, refresh=args.refresh,
                       key_env=key_env)
    if args.json:
        print(json.dumps(rows, indent=2))
        return 0
    if not rows:
        print("no models match those filters")
        return 0
    for row in rows:
        marks = "".join([
            " vision" if row["vision"] else "",
            " tools" if row["tools"] else "",
            " tested" if row["tested"] else "",
            " default" if row["default"] else ""])
        print(f"{row['provider']:12s} {row['model']}  "
              f"[{row['source']}]{marks}")
    return 0


def cmd_replay(args):
    """Replay a past run in dry-run: print its steps and timing
    table. No input is ever posted."""
    path = args.run
    if os.path.isdir(path):
        path = os.path.join(path, "log.jsonl")
    if not os.path.isfile(path):
        print(f"deskdora: no run log at {path}", file=sys.stderr)
        return 2
    from .audit import read_log
    events = read_log(path)
    timing = read_timing_jsonl(path)
    if args.json:
        print(json.dumps({
            "dry_run": True, "events": len(events),
            "timing": timing.records,
            "summary": timing.summary()}, indent=2))
        return 0
    for event in events:
        kind = event.get("kind", "?")
        detail = event.get("goal") or event.get("status") or ""
        step = event.get("step")
        if isinstance(step, dict):
            detail = step.get("action", "")
        print(f"{kind:18s} {detail}")
    if timing.records:
        print()
        print(timing.format_table())
    else:
        print("no timing records in this log")
    print("dry-run replay: no input was posted")
    return 0


def cmd_doctor(args):
    _config, key_env = _config_or_exit(args)
    from .doctor import format_text, run_doctor
    report = run_doctor(check_updates=args.check_updates)
    print(format_text(report))
    failed = report["status"] == "fail"
    specs = list(getattr(args, "ping", None) or []) \
        + list(getattr(args, "ping_spec", None) or [])
    for spec in specs:
        ok, detail = ping_provider(spec, key_env=key_env)
        print(f"[{'ok  ' if ok else 'FAIL'}] ping {spec}: {detail}")
        if ok:
            provider_id, _, model = spec.partition(":")
            if model.strip():
                mark_model_tested(provider_id.strip().lower(),
                                  model.strip())
        else:
            failed = True
    return 1 if failed else 0


def cmd_update_check(_args):
    from .updater import UpdateError, check_for_update
    try:
        info = check_for_update()
    except UpdateError as exc:
        print(f"update check failed: {exc}", file=sys.stderr)
        return 1
    if not info["update_available"]:
        print(f"DeskDora {info['current']} is the latest release.")
        return 0
    print(f"DeskDora {info['latest']} is available "
          f"(running {info['current']}).")
    print(f"Release: {info['release_url']}")
    for asset in info["assets"]:
        print(f"  {asset['name']} ({asset['size']} bytes)")
    print("Nothing was downloaded or installed. Download the "
          "package from the release page, or use the updater "
          "module to fetch it with checksum verification, then "
          "install it yourself.")
    return 0


def cmd_mcp(args):
    from .mcp_client import McpClientManager, McpError
    try:
        manager = McpClientManager()
    except McpError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    try:
        for entry in manager.discover():
            state = "enabled" if entry["enabled"] else "disabled"
            print(f"{entry['name']} ({entry['transport']}, {state}) "
                  f"{entry['target']}")
            if entry["error"]:
                print(f"  {entry['error']}")
            for tool in entry["tools"]:
                print(f"  tool: {tool['name']}")
    finally:
        manager.close_all()
    return 0


def cmd_plugins(_args):
    from .plugins import PluginRegistry
    for addon in PluginRegistry().list_all():
        state = "active" if addon["active"] else \
            "enabled" if addon["enabled"] else "disabled"
        print(f"{addon['name']} {addon['version']} "
              f"({addon['type'] or 'invalid'}, {state})")
        if addon["error"]:
            print(f"  {addon['error']}")
        if addon["permissions"]:
            print(f"  permissions: {', '.join(addon['permissions'])}")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(prog="deskdora",
                                     description="Desktop agent for Linux")
    sub = parser.add_subparsers(dest="command", required=True)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--config", default=None,
                        help="TOML config file (keys name "
                             "environment variables, never values)")
    common.add_argument("--key-env", action="append", default=[],
                        metavar="VENDOR=ENV_NAME",
                        help="map a provider to the environment "
                             "variable holding its key; repeatable")

    p_run = sub.add_parser("run", help="run one goal",
                           parents=[common])
    p_run.add_argument("goal", nargs="?", default=None)
    p_run.add_argument("--text", default=None,
                       help="the goal as text (instead of the "
                            "positional goal)")
    p_run.add_argument("--voice", action="store_true",
                       help="the goal comes from voice input")
    p_run.add_argument("--voice-file", default=None,
                       help="transcribe this audio file as the goal")
    p_run.add_argument("--planner", default="auto",
                       choices=["auto", "builtin", "ollama"])
    p_run.add_argument("--provider", default=None,
                       help="provider id (see: deskdora models)")
    p_run.add_argument("--decider", default=None,
                       help="provider id for decide questions")
    p_run.add_argument("--pointer", default=None,
                       help="provider id for the pointer lane")
    p_run.add_argument("--stt", default=None,
                       help="speech-to-text provider id")
    p_run.add_argument("--speech-language", default=None)
    p_run.add_argument("--model", default=None)
    p_run.add_argument("--dry-run", action="store_true",
                       help="plan only; post no input")
    p_run.add_argument("--live", action="store_true",
                       help="run for real (the default)")
    p_run.add_argument("--runs-dir", default=None)
    p_run.add_argument("--max-steps", type=int, default=None)
    p_run.add_argument("--max-turns", type=int, default=None)
    p_run.add_argument("--fps", type=float, default=None,
                       help="capture frames per second")
    p_run.add_argument("--display", type=int, default=None)
    p_run.add_argument("--exclude-app", action="append", default=[],
                       help="never capture this app; repeatable")
    p_run.add_argument("--capture-backend", default=None)
    p_run.add_argument("--no-tap", action="store_true",
                       help="do not watch for user takeover taps")
    p_run.add_argument("--quiet", action="store_true")
    p_run.set_defaults(fn=cmd_run)

    p_tasks = sub.add_parser("tasks", help="list gate tasks",
                             parents=[common])
    p_tasks.set_defaults(fn=cmd_tasks)

    p_bench = sub.add_parser("bench", help="run the benchmark",
                             parents=[common])
    p_bench.add_argument("--planner", default="builtin",
                         choices=["auto", "builtin", "ollama"])
    p_bench.add_argument("--model", default="qwen2.5:1.5b")
    p_bench.add_argument("--limit", type=int, default=None)
    p_bench.add_argument(
        "--isolated-desktop", action="store_true",
        help="this is a disposable desktop: benchmark cleanup "
             "may close the apps it opened. Confirmations still "
             "ask a human.")
    p_bench.set_defaults(fn=cmd_bench)

    p_serve = sub.add_parser("serve", help="start the web UI",
                             parents=[common])
    p_serve.add_argument(
        "--host", default=None,
        help="bind address (default 127.0.0.1, or the LAN address "
             "chosen in Settings > Phone companion when local "
             "network access is on). Binding a LAN address serves "
             "the phone companion over plain HTTP: trusted home "
             "network only, never forward the port")
    p_serve.add_argument("--port", type=int, default=None)
    p_serve.add_argument("--provider", default=None)
    p_serve.add_argument("--decider", default=None)
    p_serve.add_argument("--speech", default=None)
    p_serve.add_argument("--pointer", default=None)
    p_serve.set_defaults(fn=cmd_serve)

    p_doctor = sub.add_parser("doctor",
                              help="check this machine and say "
                                   "what to fix",
                              parents=[common])
    p_doctor.add_argument("--check-updates", action="store_true",
                          help="also ask GitHub about new releases")
    p_doctor.add_argument("--ping", action="append", default=[],
                          metavar="PROVIDER[:MODEL]",
                          help="prove a provider answers; "
                               "repeatable")
    p_doctor.add_argument("--ping-spec", action="append", default=[],
                          metavar="PROVIDER[:MODEL]",
                          help="same as --ping; repeatable")
    p_doctor.set_defaults(fn=cmd_doctor)

    p_update = sub.add_parser("update-check",
                              help="ask GitHub about new releases; "
                                   "downloads and installs nothing",
                              parents=[common])
    p_update.set_defaults(fn=cmd_update_check)

    p_mcp = sub.add_parser("mcp",
                           help="list configured MCP servers and "
                                "their tools",
                           parents=[common])
    p_mcp.set_defaults(fn=cmd_mcp)

    p_plugins = sub.add_parser("plugins",
                               help="list skills, plugins, and hooks",
                               parents=[common])
    p_plugins.set_defaults(fn=cmd_plugins)

    p_models = sub.add_parser("models",
                              help="list provider models",
                              parents=[common])
    p_models.add_argument("--provider", default=None)
    p_models.add_argument("--vision", action="store_true",
                          help="only models that can see images")
    p_models.add_argument("--tools", action="store_true",
                          help="only models that support tools")
    p_models.add_argument("--json", action="store_true")
    p_models.add_argument("--refresh", action="store_true",
                          help="ask providers for live lists "
                               "(cached for 24 hours)")
    p_models.set_defaults(fn=cmd_models)

    p_replay = sub.add_parser("replay",
                              help="replay a run log in dry-run",
                              parents=[common])
    p_replay.add_argument("run", help="run directory or log.jsonl")
    p_replay.add_argument("--json", action="store_true")
    p_replay.set_defaults(fn=cmd_replay)

    args = parser.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    raise SystemExit(main())
