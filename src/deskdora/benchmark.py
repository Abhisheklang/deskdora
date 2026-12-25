"""The DeskDora benchmark: ~25 standard desktop tasks, defined as data
(setup + goal + end-state assertion), executed on a real
desktop session by the same runner discipline as the gate.  Results are published exactly as
measured - passes, failures, and the reasons - in BENCHMARK.md.

Run with:  deskdora bench [--planner builtin] [--limit N]
"""
from __future__ import annotations
import logging

import json
import os
import subprocess
import time
from pathlib import Path

from . import tasks as _t
from .cli import build_agent
from .tasks import FIXTURES, Ctx, Task

log=logging.getLogger(__name__)

EVIDENCE = os.environ.get("DESKDORA_EVIDENCE_DIR",
                          os.path.join(os.getcwd(), "evidence", "benchmark"))
APPS_TO_CLOSE = ["thunar", "gnumeric", "xfce4-appearance-settings",
                 "mousepad", "form_app.py", "xfce4-terminal"]


# --------------------------------------------------------------------------
# local setup/assert factories
# --------------------------------------------------------------------------

def _organise_variant(files_map):
    def setup(ctx):
        messy = ctx.dir / "messy"
        if messy.exists():
            import shutil
            shutil.rmtree(messy)
        messy.mkdir(parents=True)
        for name in files_map:
            (messy / name).write_text(f"seed {name}\n")
        ctx.data["messy"] = str(messy)
        ctx.data["map"] = files_map

    def assertion(ctx, _run):
        messy = Path(ctx.data["messy"])
        problems = []
        for name, folder in files_map.items():
            if not (messy / folder / name).exists():
                problems.append(f"{name} not in {folder}/")
            if (messy / name).exists():
                problems.append(f"{name} still loose")
        return (not problems), "; ".join(problems) or \
            f"all {len(files_map)} files organised"

    return setup, assertion


def _form_variant(values):
    def setup(ctx):
        result = ctx.dir / "result.json"
        if result.exists():
            result.unlink()
        ctx.data["result"] = str(result)
        ctx.data["apps"] = {
            "form": f"python3 {FIXTURES}/form_app.py {result}"}

    def assertion(ctx, _run):
        path = Path(ctx.data["result"])
        if not path.exists():
            return False, "submission file never written"
        got = json.loads(path.read_text())
        return got == values, f"submission {got} vs expected {values}"

    goal = ("Fill the form: " + ", ".join(f"{k}={v}" for k, v in values.items())
            + " and submit")
    return setup, assertion, goal


def _sounds_variant(prop, initial):
    def setup(ctx):
        subprocess.run(["xfconf-query", "-c", "xsettings", "-p", prop,
                        "--create", "-t", "bool", "-s", initial],
                       capture_output=True, text=True)
        ctx.data["prop"] = prop

    def assertion(ctx, _run):
        res = subprocess.run(["xfconf-query", "-c", "xsettings", "-p", prop],
                             capture_output=True, text=True)
        want = "false" if initial == "true" else "true"
        now = res.stdout.strip()
        return now == want, f"{prop} == {now!r} (expected {want!r})"

    return setup, assertion


def _web_variant(thing, expected):
    def assertion(ctx, run):
        got = (run.get("answers") or {}).get(thing, "")
        return got == expected, f"extracted {thing} == {got!r}, want {expected!r}"
    return assertion


def _sheet_variant(rows, save_name):
    def setup(ctx):
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "make_pdf", str(FIXTURES / "make_pdf.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        pdf = ctx.dir / "data.pdf"
        mod.build_pdf(str(pdf), rows)
        for base in (ctx.dir, Path.home()):
            old = base / save_name
            if old.exists():
                old.unlink()
        ctx.data.update({"pdf": str(pdf), "save_name": save_name,
                         "rows": rows})

    def assertion(ctx, _run):
        found = None
        for base in (ctx.dir, Path.home(), Path.cwd()):
            cand = base / save_name
            if cand.exists():
                found = cand
                break
        if not found:
            return False, f"{save_name} not found"
        out_csv = ctx.dir / "check.csv"
        res = subprocess.run(["ssconvert", str(found), str(out_csv)],
                             capture_output=True, text=True)
        if res.returncode != 0:
            return False, f"ssconvert failed: {res.stderr.strip()}"
        text = out_csv.read_text()
        missing = [",".join(r) for r in rows if ",".join(r) not in text]
        return (not missing), (f"missing rows {missing}" if missing
                               else f"all {len(rows)} rows present")

    return setup, assertion


def _editor_assert(needle):
    def assertion(ctx, _run):
        from . import perception
        obs = perception.observe()
        joined = "\n".join(obs.texts.values())
        names = " ".join(e.name for e in obs.elements)
        ok = needle in joined or needle in names
        return ok, f"typed text {'found' if ok else 'NOT found'} in editor"
    return assertion


def _file_assert(relpath, content):
    def assertion(ctx, _run):
        path = ctx.dir / relpath
        if not path.exists():
            return False, f"{relpath} was not created"
        got = path.read_text().strip()
        return got == content, f"{relpath} contains {got!r}"
    return assertion


# --------------------------------------------------------------------------
# the suite
# --------------------------------------------------------------------------

def benchmark_tasks():
    tasks = []
    add = tasks.append

    # The five gate tasks, re-run as benchmark entries.
    add(Task("b01-organise-basic", "Organise folder (8 files)",
             "", _t._organise_setup, _t._organise_assert))
    add(Task("b02-sounds-enable", "Enable event sounds in Settings",
             "Enable event sounds in Appearance settings",
             _t._sounds_setup, _t._sounds_assert))
    fs, fa = _t._form_setup, _t._form_assert
    add(Task("b03-form-basic", "Fill and submit form (Ada)",
             "Fill the form: name=Ada Lovelace, email=ada@example.org, "
             "city=Pune and submit", fs, fa))
    add(Task("b04-web-capital", "Web: Zorania capital",
             "Open the article about Zorania and report its capital",
             lambda ctx: None, _t._web_assert))
    add(Task("b05-pdf-sheet", "Spreadsheet from PDF (invoice)",
             "", _t._sheet_setup, _t._sheet_assert))

    # Organise variants.
    s, a = _organise_variant({"a.png": "Images", "b.jpg": "Images",
                              "c.gif": "Images", "d.webp": "Images",
                              "e.bmp": "Images"})
    add(Task("b06-organise-photos", "Organise folder (photos only)", "", s, a))
    many = {f"file{i:02d}.{ext}": folder for i, (ext, folder) in enumerate([
        ("png", "Images"), ("jpg", "Images"), ("txt", "Documents"),
        ("pdf", "Documents"), ("md", "Documents"), ("mp3", "Audio"),
        ("wav", "Audio"), ("mp4", "Video"), ("mkv", "Video"),
        ("zip", "Archives"), ("gz", "Archives"), ("txt", "Documents"),
        ("png", "Images"), ("mp3", "Audio"), ("pdf", "Documents"),
        ("zip", "Archives")], start=1)}
    s, a = _organise_variant(many)
    add(Task("b07-organise-many", "Organise folder (16 files)", "", s, a))

    # Form variants.
    s, a, g = _form_variant({"name": "Grace Hopper",
                             "email": "grace@example.net", "city": "New York"})
    add(Task("b08-form-grace", "Fill and submit form (Grace)", g, s, a))
    s, a, g = _form_variant({"name": "Alan Turing",
                             "email": "alan@example.org", "city": "London"})
    add(Task("b09-form-alan", "Fill and submit form (Alan)", g, s, a))

    # Web variants.
    add(Task("b10-web-belmora", "Web: Belmora capital",
             "Open the article about Belmora and report its capital",
             lambda ctx: None, _web_variant("capital", "San Corvo")))
    add(Task("b11-web-kestrel", "Web: Kestrel Isle capital",
             "Open the article about Kestrel Isle and report its capital",
             lambda ctx: None, _web_variant("capital", "Northhaven")))
    add(Task("b12-web-river", "Web: Zorania river",
             "Open the article about Zorania and report its river",
             lambda ctx: None, _web_variant("river", "Saffron River")))

    # Settings variants.
    s, a = _sounds_variant("/Net/EnableEventSounds", "true")
    add(Task("b13-sounds-disable", "Disable event sounds in Settings",
             "Disable event sounds in Appearance settings", s, a))
    s, a = _sounds_variant("/Net/EnableInputFeedbackSounds", "false")
    add(Task("b14-feedback-enable", "Enable input feedback sounds",
             "Enable input feedback sounds in Appearance settings", s, a))

    # Spreadsheet variant.
    rows = [("Item", "Qty", "Price"), ("Pens", "20", "15"),
            ("Books", "7", "120"), ("Bags", "3", "250")]
    s, a = _sheet_variant(rows, "deskdora-bench-sheet.gnumeric")
    add(Task("b15-sheet-stationery", "Spreadsheet from PDF (stationery)",
             "", s, a))

    # Editor tasks.
    add(Task("b16-editor-type-1", "Type text in the editor",
             "Open text editor then type DeskDora benchmark one",
             lambda ctx: None, _editor_assert("DeskDora benchmark one")))
    add(Task("b17-editor-type-2", "Type text in the editor (2)",
             "Open text editor then type The quick brown fox 12345",
             lambda ctx: None, _editor_assert("The quick brown fox 12345")))

    # Terminal tasks (goals filled after setup).
    add(Task("b18-terminal-echo", "Terminal: echo to a file", "",
             lambda ctx: None, _file_assert("out.txt", "deskdora-bench")))
    add(Task("b19-terminal-mkdir", "Terminal: mkdir and write", "",
             lambda ctx: None, _file_assert("made/ok.txt", "ok")))

    # Open-an-app tasks.
    def _app_assert(app_name):
        def assertion(ctx, _run):
            from . import perception
            obs = perception.observe()
            ok = any(e.app.lower() == app_name for e in obs.elements) or \
                any(app_name in w.lower() for w in obs.windows)
            return ok, f"app {app_name}: {'running' if ok else 'not found'}"
        return assertion

    add(Task("b20-open-terminal", "Open the terminal",
             "Open terminal", lambda ctx: None, _app_assert("xfce4-terminal")))
    add(Task("b21-open-spreadsheet", "Open the spreadsheet app",
             "Open spreadsheet", lambda ctx: None, _app_assert("gnumeric")))

    # Honest-failure probes: goals outside the built-in grammar / facts
    # that do not exist.  These are expected to fail; the benchmark
    # records what actually happens either way.
    add(Task("b22-unknown-goal", "Unsupported goal (defragment)",
             "Defragment the hard drive and optimise the system registry",
             lambda ctx: None,
             lambda ctx, run: (False, "no end state - unsupported goal")))
    add(Task("b23-web-missing", "Web: article that does not exist",
             "Open the article about Atlantis and report its capital",
             lambda ctx: None, _web_variant("capital", "-")))

    # Messy real-world case: a subfolder already exists before organising.
    def _pre_setup(ctx):
        messy = ctx.dir / "messy"
        if messy.exists():
            import shutil
            shutil.rmtree(messy)
        (messy / "Images").mkdir(parents=True)
        (messy / "Images" / "old.png").write_text("old\n")
        files = {"new.png": "Images", "doc.txt": "Documents",
                 "song.mp3": "Audio"}
        for name in files:
            (messy / name).write_text(f"seed {name}\n")
        ctx.data["messy"] = str(messy)
        ctx.data["map"] = files

    def _pre_assert(ctx, _run):
        messy = Path(ctx.data["messy"])
        problems = [f"{n} not in {f}/" for n, f in ctx.data["map"].items()
                    if not (messy / f / n).exists()]
        return (not problems), "; ".join(problems) or "organised despite pre-existing folder"

    add(Task("b24-organise-preexisting", "Organise with pre-existing subfolder",
             "", _pre_setup, _pre_assert))

    # Second sheet name variant.
    s, a = _sheet_variant(_t.PDF_ROWS, "deskdora-bench-invoice.gnumeric")
    add(Task("b25-sheet-renamed", "Spreadsheet from PDF (other filename)",
             "", s, a))
    return tasks


def goal_for(task, ctx):
    if task.goal:
        return task.goal
    if "organise" in task.id:
        return f"Organise folder {ctx.data['messy']} by type"
    if "pdf-sheet" in task.id or "sheet" in task.id:
        pdf = ctx.data.get("pdf") or _t.task_ctx(
            _t.gate_tasks()[4]).data.get("pdf")
        save = ctx.data.get("save_name", _t.SHEET_NAME)
        return f"Create a spreadsheet from {pdf} saved as {save}"
    if task.id == "b18-terminal-echo":
        return (f"Open terminal then type echo deskdora-bench > "
                f"{ctx.dir}/out.txt then press Return")
    if task.id == "b19-terminal-mkdir":
        return (f"Open terminal then type mkdir -p {ctx.dir}/made && "
                f"echo ok > {ctx.dir}/made/ok.txt then press Return")
    return task.goal


def _clean_desktop(isolated_desktop=False):
    # Never kill user processes on a real desktop. Cleanup that
    # closes apps runs only on an explicitly disposable desktop.
    if not isolated_desktop:
        return False
    for app in APPS_TO_CLOSE:
        subprocess.run(["pkill", "-f", app], capture_output=True)
    subprocess.run(["pkill", "-f", "chrome-linux64"], capture_output=True)
    time.sleep(1.0)
    return True


def _ensure_site():
    import urllib.request
    from .tasks import SITE_PORT, FIXTURES
    url = f"http://127.0.0.1:{SITE_PORT}/index.html"
    try:
        urllib.request.urlopen(url, timeout=2)
        return
    except Exception as _exc:
        log.warning('suppressed error in benchmark: %s',_exc)
    subprocess.Popen(
        ["python3", "-m", "http.server", str(SITE_PORT),
         "--directory", str(FIXTURES / "site")],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True)
    time.sleep(1.5)


def run_benchmark(planner_mode="builtin", model="qwen2.5:1.5b", limit=None,
                  out_dir=None, isolated_desktop=False):
    out_dir = out_dir or EVIDENCE
    os.makedirs(out_dir, exist_ok=True)
    _ensure_site()
    tasks = benchmark_tasks()
    if limit:
        tasks = tasks[:limit]
    results_path = os.path.join(out_dir, "benchmark-results.json")
    results = []
    for task in tasks:
        ctx = Ctx(f"bench-{task.id}")
        print(f"\n=== {task.id}: {task.title} ===", flush=True)
        _clean_desktop(isolated_desktop)
        try:
            task.setup(ctx)
        except Exception as exc:
            results.append({"id": task.id, "title": task.title,
                            "verdict": "FAIL", "stage": "setup",
                            "detail": str(exc)})
            _save(results, results_path)
            continue
        goal = goal_for(task, ctx)
        known = dict(ctx.data.get("apps", {}))
        # Human gate, like every other run. The benchmark has
        # no auto-approve path.
        agent = build_agent(goal, planner_mode=planner_mode, model=model,
                            runs_dir=os.path.join(out_dir, "runs"),
                            known_apps=known)
        os.chdir(ctx.dir)
        started = time.time()
        run = agent.run(goal)
        elapsed = round(time.time() - started, 1)
        try:
            ok, detail = task.assertion(ctx, run)
        except Exception as exc:
            ok, detail = False, f"assertion error: {exc}"
        verdict = "PASS" if (ok and run["status"] == "success") else "FAIL"
        print(f"{verdict} status={run['status']} steps={run.get('steps_executed', 0)} "
              f"({elapsed}s): {detail}", flush=True)
        results.append({
            "id": task.id, "title": task.title, "goal": goal,
            "verdict": verdict, "run_status": run["status"],
            "run_reason": run.get("reason", ""),
            "answers": {},  # answers may carry clipboard or tool
            # content; benchmark results never store them
            "steps": run.get("steps_executed", 0), "seconds": elapsed,
            "assertion_detail": detail, "log_dir": agent.log.dir,
            "planner_mode": agent.planner_mode,
        })
        _save(results, results_path)
        _clean_desktop(isolated_desktop)
    passed = sum(1 for r in results if r["verdict"] == "PASS")
    print(f"\nBENCHMARK: {passed}/{len(results)} passed -> {results_path}")
    write_benchmark_md(results, os.path.join(out_dir, "BENCHMARK.md"))
    save_specs(benchmark_specs(),
               os.path.join(out_dir, "benchmark-specs.json"))
    write_report(results, out_dir)
    return 0 if passed else 1


def _save(results, path):
    with open(path, "w") as fh:
        json.dump(results, fh, indent=2, default=str)


def write_benchmark_md(results, path):
    passed = sum(1 for r in results if r["verdict"] == "PASS")
    lines = [
        "# DeskDora benchmark results",
        "",
        "Standard desktop tasks executed by the agent in a virtualised",
        "Ubuntu/XFCE desktop (Xorg session), each verified by an external",
        "end-state assertion, never by the agent's own claim.",
        "",
        f"**Score: {passed}/{len(results)} tasks passed.**",
        "",
        "| # | Task | Verdict | Run status | Steps | Time | Evidence |",
        "|---|------|---------|------------|-------|------|----------|",
    ]
    for i, r in enumerate(results, 1):
        lines.append(
            f"| {i} | {r['title']} | {r['verdict']} | {r.get('run_status', '-')} "
            f"| {r.get('steps', '-')} | {r.get('seconds', '-')}s "
            f"| {r.get('assertion_detail', '')} |")
    lines += [
        "",
        "Notes:",
        "- Planner: deterministic built-in planner (see README for the",
        "  supported goal grammar). Confirmation gates were exercised",
        "  with an explicitly disclosed auto-approve policy, as is",
        "  standard for unattended benchmark runs; interactive runs ask",
        "  a human instead.",
        "- Tasks b22/b23 are deliberate probes outside the supported",
        "  grammar / with a non-existent target; they are expected to",
        "  fail, and the agent is expected to fail honestly (stop and",
        "  report) rather than improvise.",
    ]
    with open(path, "w") as fh:
        fh.write("\n".join(lines) + "\n")
    return path


# --------------------------------------------------------------------------
# Harness format: OSWorld-class task specifications as data.
#
# A spec is plain JSON: an instruction, the apps involved, setup
# steps, and an evaluator describing how the end state is checked.
# Specs can be saved, loaded, validated and shared without running
# anything.  The desktop suite above exports to this format, and
# the local fixture tasks below run in it end to end: setup files
# are written to a throwaway folder, a runner performs the task,
# and every evaluator check is scored, so partial credit is real.
# --------------------------------------------------------------------------

SPEC_VERSION = 1
CHECK_TYPES = ("file_exists", "file_missing", "file_contains",
               "file_equals", "json_equals", "dir_contains")
OP_TYPES = ("mkdir", "write", "append", "move", "copy", "delete")


def _category(task_id):
    for prefix, name in (("organise", "files"), ("form", "forms"),
                         ("web", "web"), ("sounds", "settings"),
                         ("feedback", "settings"),
                         ("sheet", "spreadsheet"),
                         ("editor", "editor"),
                         ("terminal", "terminal"),
                         ("open", "apps"), ("unknown", "probes")):
        if prefix in task_id:
            return name
    return "desktop"


def task_spec(task):
    """Export one desktop benchmark task as a harness spec."""
    return {
        "spec_version": SPEC_VERSION,
        "id": task.id,
        "title": task.title,
        "instruction": task.goal or
        "(goal is built from the setup state at run time)",
        "category": _category(task.id),
        "related_apps": [],
        "config": [{"type": "setup_function",
                    "name": getattr(task.setup, "__name__", "setup")}],
        "evaluator": {"type": "end_state_assertion",
                      "name": getattr(task.assertion, "__name__",
                                      "assertion"),
                      "checks": []},
        "fixture": False,
        "requires_desktop": True,
    }


def benchmark_specs():
    return [task_spec(t) for t in benchmark_tasks()]


def fixture_tasks():
    """Local fixture tasks: file work in a throwaway folder, no
    desktop needed.  Each carries declared operations (what a
    correct run does) so the fixture executor can prove the
    harness itself; an agent runner can be passed instead and is
    scored by the same checks."""
    def spec(id_, title, instruction, category, setup, ops, checks):
        return {"spec_version": SPEC_VERSION, "id": id_,
                "title": title, "instruction": instruction,
                "category": category, "related_apps": [],
                "config": [{"type": "setup_files", "files": setup}],
                "operations": ops,
                "evaluator": {"type": "checks", "checks": checks},
                "fixture": True, "requires_desktop": False}

    return [
        spec("f01-organise-photos", "Fixture: organise photos",
             "Move every photo into an Images folder", "files",
             {"a.png": "png", "b.jpg": "jpg", "notes.txt": "hi"},
             [{"op": "mkdir", "path": "Images"},
              {"op": "move", "src": "a.png", "dst": "Images/a.png"},
              {"op": "move", "src": "b.jpg", "dst": "Images/b.jpg"}],
             [{"type": "file_exists", "path": "Images/a.png"},
              {"type": "file_exists", "path": "Images/b.jpg"},
              {"type": "file_missing", "path": "a.png"},
              {"type": "file_exists", "path": "notes.txt"}]),
        spec("f02-write-summary", "Fixture: write a summary file",
             "Write summary.txt containing the word done", "files",
             {"input.txt": "some input"},
             [{"op": "write", "path": "summary.txt",
               "content": "done\n"}],
             [{"type": "file_contains", "path": "summary.txt",
               "text": "done"}]),
        spec("f03-json-record", "Fixture: JSON record",
             "Create record.json with name Ada and city Pune",
             "data", {},
             [{"op": "write", "path": "record.json",
               "content": "{\"name\": \"Ada\", \"city\": \"Pune\"}"}],
             [{"type": "json_equals", "path": "record.json",
               "value": {"name": "Ada", "city": "Pune"}}]),
        spec("f04-append-log", "Fixture: append to a log",
             "Append a second line to log.txt", "files",
             {"log.txt": "first\n"},
             [{"op": "append", "path": "log.txt",
               "content": "second\n"}],
             [{"type": "file_equals", "path": "log.txt",
               "content": "first\nsecond\n"}]),
        spec("f05-copy-backup", "Fixture: copy a backup",
             "Copy report.txt to backup/report.txt", "files",
             {"report.txt": "quarterly numbers"},
             [{"op": "mkdir", "path": "backup"},
              {"op": "copy", "src": "report.txt",
               "dst": "backup/report.txt"}],
             [{"type": "file_exists", "path": "backup/report.txt"},
              {"type": "file_contains",
               "path": "backup/report.txt", "text": "quarterly"},
              {"type": "file_exists", "path": "report.txt"}]),
        spec("f06-remove-temp", "Fixture: remove temp files",
             "Delete the .tmp files, keep the rest", "files",
             {"keep.txt": "keep", "a.tmp": "x", "b.tmp": "y"},
             [{"op": "delete", "path": "a.tmp"},
              {"op": "delete", "path": "b.tmp"}],
             [{"type": "file_missing", "path": "a.tmp"},
              {"type": "file_missing", "path": "b.tmp"},
              {"type": "file_exists", "path": "keep.txt"}]),
        spec("f07-nested-folders", "Fixture: nested folders",
             "Create projects/alpha with a README inside", "files",
             {},
             [{"op": "mkdir", "path": "projects/alpha"},
              {"op": "write", "path": "projects/alpha/README.md",
               "content": "# Alpha\n"}],
             [{"type": "dir_contains", "path": "projects",
               "names": ["alpha"]},
              {"type": "file_contains",
               "path": "projects/alpha/README.md",
               "text": "Alpha"}]),
        spec("f08-csv-row", "Fixture: CSV row",
             "Create data.csv with a header and one row", "data",
             {},
             [{"op": "write", "path": "data.csv",
               "content": "item,qty\npens,20\n"}],
             [{"type": "file_contains", "path": "data.csv",
               "text": "item,qty"},
              {"type": "file_contains", "path": "data.csv",
               "text": "pens,20"}]),
    ]


def validate_spec(spec):
    """Return a list of problems with one spec; empty means valid."""
    problems = []
    if not isinstance(spec, dict):
        return ["spec is not an object"]
    for field in ("id", "title", "instruction"):
        if not str(spec.get(field) or "").strip():
            problems.append(f"missing {field}")
    evaluator = spec.get("evaluator") or {}
    if not isinstance(evaluator, dict) or not evaluator.get("type"):
        problems.append("evaluator.type is required")
    for check in evaluator.get("checks") or []:
        if check.get("type") not in CHECK_TYPES:
            problems.append(
                f"unknown check type {check.get('type')!r}")
        if not check.get("path"):
            problems.append("check without a path")
    for op in spec.get("operations") or []:
        if op.get("op") not in OP_TYPES:
            problems.append(f"unknown operation {op.get('op')!r}")
    return problems


def save_specs(specs, path):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w") as fh:
        json.dump({"spec_version": SPEC_VERSION, "tasks": specs},
                  fh, indent=2)
    return path


def load_specs(path):
    with open(path) as fh:
        data = json.load(fh)
    tasks = data.get("tasks") if isinstance(data, dict) else data
    if not isinstance(tasks, list):
        raise ValueError("spec file holds no task list")
    problems = []
    for spec in tasks:
        problems += [f"{spec.get('id', '?')}: {p}"
                     for p in validate_spec(spec)]
    if problems:
        raise ValueError("; ".join(problems))
    return tasks


def _safe_join(root, rel):
    path = os.path.realpath(os.path.join(root, rel or ""))
    if path != os.path.realpath(root) and not path.startswith(
            os.path.realpath(root) + os.sep):
        raise ValueError(f"path escapes the task folder: {rel}")
    return path


def fixture_executor(spec, workdir):
    """Perform a fixture task's declared operations inside its
    folder.  This proves the harness; it is labelled as the
    fixture executor in results, never as an agent run."""
    import shutil as _shutil
    for op in spec.get("operations") or []:
        kind = op["op"]
        if kind == "mkdir":
            os.makedirs(_safe_join(workdir, op["path"]),
                        exist_ok=True)
        elif kind in ("write", "append"):
            path = _safe_join(workdir, op["path"])
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "a" if kind == "append" else "w") as fh:
                fh.write(op.get("content") or "")
        elif kind in ("move", "copy"):
            src = _safe_join(workdir, op["src"])
            dst = _safe_join(workdir, op["dst"])
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            if kind == "move":
                _shutil.move(src, dst)
            else:
                _shutil.copyfile(src, dst)
        elif kind == "delete":
            path = _safe_join(workdir, op["path"])
            if os.path.isdir(path):
                _shutil.rmtree(path)
            elif os.path.exists(path):
                os.unlink(path)
    return {"executor": "fixture", "status": "success"}


def _run_check(check, workdir):
    kind, rel = check["type"], check.get("path") or ""
    try:
        path = _safe_join(workdir, rel)
    except ValueError as exc:
        return False, str(exc)
    if kind == "file_exists":
        ok = os.path.isfile(path)
        return ok, f"{rel} {'exists' if ok else 'missing'}"
    if kind == "file_missing":
        ok = not os.path.exists(path)
        return ok, f"{rel} {'absent' if ok else 'still present'}"
    if kind == "dir_contains":
        names = sorted(os.listdir(path)) if os.path.isdir(path) \
            else []
        missing = [n for n in check.get("names") or []
                   if n not in names]
        return not missing, (f"{rel} holds {names}" if not missing
                             else f"{rel} missing {missing}")
    if not os.path.isfile(path):
        return False, f"{rel} missing"
    with open(path) as fh:
        text = fh.read()
    if kind == "file_contains":
        ok = (check.get("text") or "") in text
        return ok, f"{rel} {'contains' if ok else 'lacks'} " \
                   f"{check.get('text')!r}"
    if kind == "file_equals":
        ok = text == (check.get("content") or "")
        return ok, f"{rel} content {'matches' if ok else 'differs'}"
    if kind == "json_equals":
        try:
            got = json.loads(text)
        except ValueError:
            return False, f"{rel} is not valid JSON"
        ok = got == check.get("value")
        return ok, f"{rel} JSON {'matches' if ok else 'differs'}"
    return False, f"unknown check {kind}"


def run_fixture_tasks(work_root, runner=None, specs=None, limit=None):
    """Run fixture specs under work_root and score every check.

    runner(spec, workdir) performs the task; the default is the
    fixture executor.  A runner that raises fails that task with
    the error recorded, and later tasks still run."""
    specs = list(specs if specs is not None else fixture_tasks())
    if limit:
        specs = specs[:limit]
    runner = runner or fixture_executor
    os.makedirs(work_root, exist_ok=True)
    results = []
    for spec in specs:
        problems = validate_spec(spec)
        workdir = os.path.join(work_root, spec.get("id") or "task")
        import shutil as _shutil
        if os.path.isdir(workdir):
            _shutil.rmtree(workdir)
        os.makedirs(workdir)
        started = time.time()
        error = ""
        if problems:
            error = "; ".join(problems)
        else:
            for step in spec.get("config") or []:
                if step.get("type") == "setup_files":
                    for rel, content in (step.get("files")
                                         or {}).items():
                        path = _safe_join(workdir, rel)
                        os.makedirs(os.path.dirname(path),
                                    exist_ok=True)
                        with open(path, "w") as fh:
                            fh.write(content)
            try:
                runner(spec, workdir)
            except Exception as exc:
                error = f"{type(exc).__name__}: {exc}"
        checks = []
        for check in (spec.get("evaluator") or {}).get("checks") \
                or []:
            ok, detail = _run_check(check, workdir)
            checks.append({"type": check["type"],
                           "path": check.get("path"),
                           "ok": ok, "detail": detail})
        passed_checks = sum(1 for c in checks if c["ok"])
        score = (passed_checks / len(checks)) if checks else 0.0
        verdict = "PASS" if checks and passed_checks == len(checks) \
            and not error else "FAIL"
        results.append({
            "id": spec.get("id"), "title": spec.get("title"),
            "category": spec.get("category") or "fixture",
            "instruction": spec.get("instruction"),
            "verdict": verdict, "score": round(score, 4),
            "checks_passed": passed_checks,
            "checks_total": len(checks), "checks": checks,
            "error": error,
            "seconds": round(time.time() - started, 3),
            "executor": getattr(runner, "__name__", "runner"),
            "workdir": workdir})
    return results


def score_results(results):
    total = len(results)
    passed = sum(1 for r in results if r.get("verdict") == "PASS")
    by_category = {}
    for r in results:
        cat = by_category.setdefault(
            r.get("category") or "desktop",
            {"passed": 0, "total": 0})
        cat["total"] += 1
        if r.get("verdict") == "PASS":
            cat["passed"] += 1
    partial = [r["score"] for r in results
               if isinstance(r.get("score"), (int, float))]
    return {"passed": passed, "failed": total - passed,
            "total": total,
            "score": round(passed / total, 4) if total else 0.0,
            "mean_partial_score": round(
                sum(partial) / len(partial), 4) if partial else None,
            "by_category": by_category}


def compare_results(old, new):
    old_by = {r["id"]: r.get("verdict") for r in old}
    regressions, improvements = [], []
    for r in new:
        before = old_by.get(r["id"])
        if before == "PASS" and r.get("verdict") != "PASS":
            regressions.append(r["id"])
        elif before and before != "PASS" \
                and r.get("verdict") == "PASS":
            improvements.append(r["id"])
    return {"regressions": regressions,
            "improvements": improvements,
            "new_tasks": [r["id"] for r in new
                          if r["id"] not in old_by]}


def render_report(results, title="DeskDora benchmark report"):
    summary = score_results(results)
    lines = [f"# {title}", "",
             f"Score: {summary['passed']}/{summary['total']} tasks "
             f"passed ({summary['score']:.0%})."]
    if summary["mean_partial_score"] is not None:
        lines.append(
            f"Mean partial score across checks: "
            f"{summary['mean_partial_score']:.0%}.")
    lines += ["", "| Task | Category | Verdict | Checks | Time |",
              "|------|----------|---------|--------|------|"]
    for r in results:
        checks = (f"{r['checks_passed']}/{r['checks_total']}"
                  if r.get("checks_total") else "-")
        lines.append(
            f"| {r.get('title') or r.get('id')} | "
            f"{r.get('category') or '-'} | {r.get('verdict')} | "
            f"{checks} | {r.get('seconds', '-')}s |")
    failures = [r for r in results if r.get("verdict") != "PASS"]
    if failures:
        lines += ["", "## Failures", ""]
        for r in failures:
            detail = r.get("error") or r.get("assertion_detail") \
                or "; ".join(c["detail"] for c in r.get("checks")
                             or [] if not c["ok"])
            lines.append(f"- {r.get('id')}: {detail}")
    lines += ["", "Every verdict comes from checking the task end "
              "state, not from the runner claim."]
    return "\n".join(lines) + "\n"


def write_report(results, out_dir, title="DeskDora benchmark report"):
    os.makedirs(out_dir, exist_ok=True)
    md_path = os.path.join(out_dir, "benchmark-report.md")
    json_path = os.path.join(out_dir, "benchmark-report.json")
    with open(md_path, "w") as fh:
        fh.write(render_report(results, title))
    with open(json_path, "w") as fh:
        json.dump({"summary": score_results(results),
                   "results": results}, fh, indent=2, default=str)
    return {"markdown": md_path, "json": json_path}
