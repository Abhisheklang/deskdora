"""Test rigs are headless: no desktop session, no AT-SPI.

The permission gate would block every run-starting test, so the
suite uses the operator escape hatch. The gate itself is covered
in test_permissions.py with explicit probes and environments.
"""
import os

os.environ.setdefault("DESKDORA_SKIP_PERMISSION_CHECK", "1")
# The kill switch stop file must never be the operator's real one:
# a test that trips it would otherwise stop every later test (and
# the real app) until someone clears it by hand.
import tempfile
os.environ.setdefault(
    "DESKDORA_STOP_FILE",
    os.path.join(tempfile.mkdtemp(prefix="deskdora-test-"), "STOP"))
