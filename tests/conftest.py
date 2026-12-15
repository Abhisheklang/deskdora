"""Test rigs are headless: no desktop session, no AT-SPI.

The permission gate would block every run-starting test, so the
suite uses the operator escape hatch. The gate itself is covered
in test_permissions.py with explicit probes and environments.
"""
import os

os.environ.setdefault("DESKDORA_SKIP_PERMISSION_CHECK", "1")
