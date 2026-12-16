#!/usr/bin/env python3
"""Repository hygiene gate, run in CI and by the test suite.

Checks, without any network access:

* every GitHub Action is pinned to a full commit SHA with a
  version comment, so a moved tag cannot change what CI runs;
* every workflow declares top-level permissions and every job has
  a timeout, so a hung or over-privileged job fails closed;
* no workflow uses pull_request_target, and no run step reads a
  secret directly (secrets belong in env, scoped to one step);
* no machine-specific paths or personal email addresses are
  committed in text files. The one public project address pattern
  allowed is none: contact happens through GitHub.

Exit code 1 with one line per problem when anything fails.
"""

from __future__ import annotations

import os
import re
import sys

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))

USES_RE = re.compile(r"^\s*-?\s*uses:\s*(\S+)(?:\s*#\s*(\S+))?\s*$")
PINNED_RE = re.compile(r"^[\w.-]+/[\w./-]+@[0-9a-f]{40}$")
EMAIL_RE = re.compile(
    r"\b[A-Za-z0-9._%+-]+@(gmail|yahoo|hotmail|outlook|icloud|"
    r"protonmail|proton)\.[A-Za-z]{2,}\b"
)
MACHINE_PATH_RE = re.compile(
    r"(/home/[A-Za-z0-9._-]+/|/Users/[A-Za-z0-9._-]+/|"
    r"[A-Za-z]:\\Users\\[A-Za-z0-9._-]+\\)"
)

TEXT_SUFFIXES = {
    ".py",
    ".md",
    ".yml",
    ".yaml",
    ".toml",
    ".txt",
    ".html",
    ".js",
    ".css",
    ".json",
    ".sh",
    ".cfg",
    ".ini",
}
SKIP_DIRS = {".git", "__pycache__", "node_modules", ".venv", "dist"}


def workflow_problems(path, text):
    problems = []
    name = os.path.relpath(path, ROOT)
    if "pull_request_target" in text:
        problems.append(f"{name}: pull_request_target is not allowed")
    if not re.search(r"^permissions:", text, re.MULTILINE):
        problems.append(f"{name}: no top-level permissions block")
    jobs = re.findall(r"^  ([\w-]+):\s*$", text, re.MULTILINE)
    timeouts = text.count("timeout-minutes:")
    # "on:" children also match the job pattern; count only blocks
    # that carry runs-on or uses at job level.
    job_blocks = re.split(r"^  (?=[\w-]+:\s*$)", text, flags=re.MULTILINE)[1:]
    real_jobs = [
        block
        for block in job_blocks
        if re.search(r"^    (runs-on|uses):", block, re.MULTILINE)
    ]
    if len(real_jobs) > timeouts:
        problems.append(
            f"{name}: {len(real_jobs)} jobs but {timeouts} "
            "timeout-minutes entries; every job needs one"
        )
    del jobs
    for line in text.splitlines():
        match = USES_RE.match(line)
        if match:
            ref, comment = match.groups()
            if ref.startswith("./"):
                continue
            if not PINNED_RE.match(ref):
                problems.append(f"{name}: action not pinned to a full SHA: {ref}")
            elif not comment:
                problems.append(f"{name}: pinned action needs a version comment: {ref}")
        if re.search(r"run:.*\$\{\{\s*secrets\.", line):
            problems.append(
                f"{name}: secret interpolated into a run step; "
                "pass it through env instead"
            )
    return problems


def leak_problems(path, text):
    problems = []
    name = os.path.relpath(path, ROOT)
    for match in EMAIL_RE.finditer(text):
        problems.append(f"{name}: personal email address committed: {match.group(0)}")
    for match in MACHINE_PATH_RE.finditer(text):
        # Documentation placeholders are fine; a real username is not.
        if re.search(r"/(me|you|user|test|u|x|runner|example)/", match.group(0)):
            continue
        problems.append(f"{name}: machine-specific path committed: {match.group(0)}")
    return problems


def collect(root=ROOT):
    problems = []
    workflows = os.path.join(root, ".github", "workflows")
    if os.path.isdir(workflows):
        for entry in sorted(os.listdir(workflows)):
            if entry.endswith((".yml", ".yaml")):
                path = os.path.join(workflows, entry)
                with open(path, encoding="utf-8") as fh:
                    problems += workflow_problems(path, fh.read())
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for entry in filenames:
            if os.path.splitext(entry)[1] not in TEXT_SUFFIXES:
                continue
            path = os.path.join(dirpath, entry)
            if os.path.abspath(path) == os.path.abspath(__file__):
                continue  # this file names the patterns it hunts
            try:
                with open(path, encoding="utf-8", errors="strict") as fh:
                    text = fh.read()
            except (OSError, UnicodeDecodeError):
                continue
            problems += leak_problems(path, text)
    return problems


def main():
    problems = collect()
    for problem in problems:
        print(problem)
    if problems:
        print(f"repo hygiene: {len(problems)} problem(s)")
        return 1
    print("repo hygiene: clean")
    return 0


if __name__ == "__main__":
    sys.exit(main())
